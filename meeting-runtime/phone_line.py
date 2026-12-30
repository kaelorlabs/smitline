"""Phone calls: Twilio Media Streams on one side, a GPT-Live session on the other.

Twilio sends and receives G.711 mu-law at 8 kHz, which GPT-Live accepts
directly (audio/pcmu), so audio passes through without conversion. GPT-Live
owns turn-taking and barge-in. This module only paces output so that an
interruption leaves little buffered speech, watches for the end of the call,
and turns backend tool calls into telephony actions.
"""
import asyncio
import base64
import collections
import json
import math
import os
import logging
import secrets
import time

from call_brief import CallBrief, default_voice, normalize_phone, validate_webhook_url
from barge_in import SpeechDetector, frame_level_db
from call_costs import provider_price_from
from meeting_lifecycle import (
    GOODBYE_QUIET_SECONDS, machine_prompt, only_closing, voicemail_prompt,
)
from call_hooks import CallRefused
from call_hooks import LineNotReady as NotReady
import ops_log
from phone_goodbye import GOODBYE_POLL, GoodbyeMixin
from phone_hold import MUSIC_LEVEL_DB, HoldMixin, resume_input
from phone_menu import LISTEN_FIRST_MS, MenuMixin
from phone_keys import KEY_GAP_SECONDS, PAUSE, PAUSE_SECONDS, key_payload, menu_keys, shown_keys
from phone_owner import OWNER_MAX_MINUTES, OwnerLegMixin
from phone_reply import ReplyMixin
from phone_voicemail import VoicemailMixin
from phone_prompts import (
    DEFAULT_BACKEND_MODEL, HANGUP_YIELDED, ai_reminder, delegation_config, disclosure_reminder, goodbye_cue,
    contact_name, greeting_name, machine_hint, names, opening_cue, states_ai, voice_instructions,
    voicemail_disclosure,
)
from briefing import backend_background, contact_for, voice_input, voice_notes
from call_result import FEW_WORDS, NO_MESSAGE_NOTE
from call_requests import (
    MAX_REQUESTS, TELL_MAX_WAIT, TELL_QUIET, ClaimWatch, RequestDesk, appends, pause_cue, told,
    tool_output,
)
from call_recorder import CallRecorder
from listening import AudioTap
from live_sip import LiveSideband, LiveSipClient, LiveSipError, openai_sip_uri, sip_session
from twilio_client import client_for, dial_twiml, sip_dial_twiml, stream_twiml
from voice_core import (
    PCMU8, BackendSteps, LiveSession, LiveSessionError, backend_usage_from, function_call_from,
    live_model, session_config, worth_retrying,
)


log = logging.getLogger('smitline.phone')

# The provider keeps this much speech buffered, so network jitter does not chop it; a
# barge-in clears it at once.
OUTPUT_LEAD_SECONDS = 0.6
# When nothing is left playing, speech starts only once this much of it has arrived (or has
# waited this long), so the provider holds a reserve from the first word: recordings showed
# 20 ms silent slots where GPT-Live's audio arrived just in time.
OUTPUT_CUSHION_SECONDS = 0.12
# GPT-Live streams its speech, silence included, at about real time: 0.97x of SignalWire's
# clock on a traced call, with seconds as slow as 0.7x. So the provider's buffer is kept near
# this target by sending silence after a silent frame while it is below it (the pause grows),
# and silent frames are dropped once this much is waiting, so the delay cannot grow. Only
# pauses change length; speech is never cut. A silent frame is quiet, not empty (a breath, the
# end of a word), so it is never what a pause grows by: sent again every 20 ms, it is a buzz.
OUTPUT_TARGET_SECONDS = 0.3
OUTPUT_MAX_SECONDS = 1.2
# Quieter than this, a 20 ms frame of the assistant's audio is a pause.
SILENT_FRAME_DB = -48.0
# GPT-Live owns barge-in: it decides whether the other person is taking the floor or is only
# a "mhm", a TV or someone in the background, and stops making speech only for the first. It
# sends no event when it stops, and it makes speech faster than it plays, so what it made but
# nobody has heard yet would still play. So: when the other person starts talking (heard
# locally, barge_in.py) while the model is still making speech (some came within YIELD_ACTIVE
# seconds), it has yielded once, within YIELD_WINDOW, both (1) its speech has stopped for
# YIELD_GAP seconds and (2) it has transcribed words from them; then the unheard rest is
# dropped. If its speech carries on, it chose to keep talking; if it heard no words, it was
# noise and the model merely finished. Either way nothing is touched. Its own pauses mid-turn
# are almost all under 0.3 s on recorded calls.
YIELD_ACTIVE = 0.5
YIELD_GAP = 0.5
YIELD_WINDOW = 3.0
YIELD_POLL = 0.05
# Speech this long is a turn; the reply delay is measured from its end.
TURN_MIN_MS = 300
DRAIN_TIMEOUT = 8.0
# The opening starts when the other person has finished their hello (heard locally), or
# after this long if they say nothing.
OPENING_DELAY = 1.5
# The voice's words become a line of the transcript once no more have come for this long. Before,
# they waited for the other side's next words, so an agent following the call live saw what the
# voice said seconds late, or only after the answer to it. The other side's words wait no longer
# either: they used to wait for the voice's answer, so when none came nobody saw what was said.
AGENT_LINE_QUIET = 1.5
OTHER_LINE_QUIET = 1.5
# First words longer than a hello (a call screener, a voicemail greeting) have finished only
# after this much quiet, not the detector's usual 450 ms; that waits out their pauses.
OPENING_LONG_WORDS_MS = 1500
OPENING_LONG_QUIET = 1.2
SILENCE_PROMPT_SECONDS = 12.0
SILENCE_END_SECONDS = 65.0
# Turns of ours in a row that got no words back. After this many, once the line has been quiet
# for SILENCE_PROMPT_SECONDS again, nobody is answering and the call ends.
UNANSWERED_TURNS = 3
AGENT_TURN_GAP_SECONDS = 2.0  # a pause this long in the agent's words starts a new turn
WRAP_UP_SECONDS = 60.0
RING_SECONDS = 30
# How long to wait for the media stream or a final status after dialing, before
# asking Twilio directly. Covers the ring time plus a lost callback.
CONNECT_TIMEOUT = RING_SECONDS + 45.0
LIVE_CONNECT_TIMEOUT = 20.0
# Extra time past maxMinutes before a connected call is ended regardless.
OVERRUN_SECONDS = 180.0
# The voice has opened once it has said this many words; fewer is a hello that was cut off.
OPENING_WORDS = 8
# How long a hang-up waits for a missing AI disclosure to be said first.
DISCLOSE_BEFORE_END_SECONDS = 10.0
# How often the voice is asked for the rest of its hello, when people keep cutting in on it.
OPENING_REMINDERS = 3
# How many times a hang-up may give way to the other person still talking.
MAX_HANGUP_YIELDS = 2
# After a goodbye: how often to look, and how recent a line from them still counts as talking
# (transcripts arrive a little after the audio the detector hears).
GOODBYE_HEARD_SECONDS = 0.8
# How often the wait to tell an answer at a pause looks (_tell_at_pause).
TELL_POLL = 0.1
# On direct SIP the model's speech plays at OpenAI; its reflected copy going quiet for
# this long means the goodbye has finished.
SIP_SPEECH_TAIL = 1.2
# At a voicemail (see PhoneSession._after_voicemail): quiet this long after the agent's message
# ends the call, and the call ends at the latest this long after the voicemail prompt
# (SMITLINE_VOICEMAIL_MAX_SECONDS; 0 turns that off).
VOICEMAIL_QUIET_SECONDS = 3.0
VOICEMAIL_MAX_SECONDS = 60.0
TWILIO_TERMINAL = {
    'completed': 'hangup', 'busy': 'busy', 'no-answer': 'no_answer', 'failed': 'error',
    'canceled': 'canceled',
}


class UtteranceJoiner:
    """Join GPT-Live transcript fragments into readable lines per speaker."""

    def __init__(self, gap_ms=1500):
        self.gap_ms = gap_ms
        self.speaker = None
        self.parts = []
        self.starts = []  # when each part started (start_ms)
        self.last_end = None

    def add(self, speaker, text, start_ms=None, end_ms=None):
        flushed = []
        gap = (start_ms is not None and self.last_end is not None
               and start_ms - self.last_end > self.gap_ms)
        if self.parts and (speaker != self.speaker or gap):
            flushed = self.flush()
        self.speaker = speaker
        previous = self.parts[-1] if self.parts else ''
        if previous and text and previous[-1] in '.?!,;:' and text[0].isalnum():
            text = ' ' + text  # "Let me check." + "I can" must not read "check.I can"
        self.parts.append(text)
        self.starts.append(start_ms)
        if end_ms is not None:
            self.last_end = end_ms
        return flushed

    def drop_from(self, ms):
        """Take back the parts that start at `ms` or later: they were never heard."""
        keep = len(self.parts_before(ms))
        del self.parts[keep:], self.starts[keep:]

    def parts_before(self, ms):
        keep = next((i for i, start in enumerate(self.starts) if start is not None and start >= ms),
                    len(self.parts))
        return self.parts[:keep]

    def flush(self):
        # A sentence's full stop can arrive after its line was written: no line starts with one.
        text = ''.join(self.parts).lstrip(' \t\n.,;:!?').rstrip()
        speaker = self.speaker
        self.parts, self.starts = [], []
        return [(speaker, ' '.join(text.split()))] if text else []


class ProviderClock:
    """The phone provider's audio clock, recovered from the timestamps on the audio it sends.

    Pacing by this computer's clock fails when that clock runs at the wrong rate: under WSL2
    the monotonic clock measured 6% slow, so speech went out slower than the provider played
    it and its buffer ran dry one silent 20 ms frame at a time. Twilio and SignalWire stamp
    every incoming frame with the milliseconds of audio since the stream began. Their time now
    is the stamp of the least delayed recent frame, plus the time since, at the measured rate.
    Until stamps arrive it is this computer's clock.

    The rate and the reference come from a pass over the whole window once a second
    (RESCAN). A pass on every frame, 50 a second per call over about 1,000 frames, took 43% of
    the call server's CPU at 40 calls at once (Smitline Cloud's load test, 2026-11-26).
    Between passes the rate holds still, so the newest frame can only move the reference
    forward, when it is the least delayed yet.
    """

    WINDOW = 20.0  # seconds of recent frames used for the rate and the reference
    MIN_SPAN = 2.0  # the rate is measured once frames span this long
    RESCAN = 1.0  # seconds between passes over the window

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.rate = 1.0
        self._frames = collections.deque()  # (our time, their time), both in seconds
        self._offset = None
        self._scanned = None

    def observe(self, stamp_ms):
        try:
            theirs = int(stamp_ms) / 1000
        except (TypeError, ValueError):
            return
        ours = self.clock()
        frames = self._frames
        frames.append((ours, theirs))
        while len(frames) > 2 and frames[0][0] < ours - self.WINDOW:
            frames.popleft()
        if self._offset is not None and ours - self._scanned < self.RESCAN:
            self._offset = max(self._offset, theirs - ours * self.rate)
            return
        first_ours, first_theirs = frames[0]
        if ours - first_ours >= self.MIN_SPAN and theirs > first_theirs:
            self.rate = min(1.25, max(0.8, (theirs - first_theirs) / (ours - first_ours)))
        # A frame that arrived late would put their time behind; the earliest arrival is truest.
        self._offset = max(theirs_at - ours_at * self.rate for ours_at, theirs_at in frames)
        self._scanned = ours

    def __call__(self):
        now = self.clock()
        if self._offset is None:
            return now
        return self._offset + now * self.rate


class OutputPacer:
    """Send model audio to the provider no more than a short lead ahead of playback.

    Audio goes out in whole 20 ms frames, so what the provider has buffered never exceeds the
    lead plus one frame, whatever size GPT-Live's deltas are; a delta's odd tail waits for the
    next one, or is padded with silence when speech stops. The provider's buffer is kept near
    OUTPUT_TARGET_SECONDS by lengthening and trimming pauses (see there). A recorded call showed
    SignalWire playing a 20 ms silent slot for every mark, so a mark goes out only after a
    silent frame, at most once a second, or once audio stops arriving. When GPT-Live stops
    talking because the other person interrupted it, flush() drops what is still unheard.
    """

    FRAME_BYTES = 160  # 20 ms of 8 kHz mu-law
    SILENCE = b'\xff'  # mu-law zero
    SILENT_FRAME = base64.b64encode(SILENCE * FRAME_BYTES).decode('ascii')  # as it is queued
    # How long a delta's odd tail waits for the next delta before it is padded and sent.
    TAIL_WAIT = 0.06
    # A late frame this far past the end of playback left the listener a gap; a longer quiet
    # is a pause between turns, not a gap.
    GAP_MIN = 0.01
    GAP_MAX = 1.0
    # A mark goes out after a silent frame at most this often, or after audio stops this long.
    MARK_EVERY = 1.0
    MARK_IDLE = 0.15

    def __init__(self, send, *, lead=OUTPUT_LEAD_SECONDS, cushion=OUTPUT_CUSHION_SECONDS,
                 target=OUTPUT_TARGET_SECONDS, most=OUTPUT_MAX_SECONDS, clock=time.monotonic,
                 sleep=asyncio.sleep, bytes_per_second=8000, trace=None):
        self._send = send
        self._trace = trace or (lambda kind, **data: None)
        self.lead = lead
        self.cushion = cushion
        self.target = target
        self.most = most
        self.clock = clock
        self.sleep = sleep
        self.bytes_per_second = bytes_per_second
        self.queue = collections.deque()
        self.queued_bytes = 0
        self.max_unplayed = 0.0
        self.play_until = 0.0
        self.sent_marks = 0
        self.played_marks = 0
        # count/totalMs: the provider ran dry; audible: it ran dry just before speech.
        self.gaps = {'count': 0, 'totalMs': 0, 'starved': 0, 'audible': 0}
        self.stretch = {'addedMs': 0, 'trimmedMs': 0}
        self._mark_owed = False
        self._last_mark = None
        self._sent = collections.deque()  # (payload, last, starts playing at)
        self._next = None  # the frame run() holds while waiting to send it
        self._tail = b''  # a delta's last bytes, short of a whole frame
        self._ready = asyncio.Event()
        self._continuous = False  # the next frame continues speech already playing
        self._drained = asyncio.Event()
        self._drained.set()
        # When the last frame of speech sent finishes playing. GPT-Live streams silence between
        # turns, so the queue is rarely empty: speech, not the queue, says when a goodbye ended.
        self.speech_until = 0.0

    def offer(self, payload):
        self._drained.clear()
        audio = base64.b64decode(payload)
        self.queued_bytes += len(audio)
        audio = self._tail + audio
        whole = len(audio) - len(audio) % self.FRAME_BYTES
        self._tail = audio[whole:]
        for start in range(0, whole, self.FRAME_BYTES):
            self._queue_frame(audio[start:start + self.FRAME_BYTES])
        self.max_unplayed = max(self.max_unplayed, self.unplayed_seconds())
        self._ready.set()

    def _queue_frame(self, frame):
        self.queue.append((base64.b64encode(frame).decode('ascii'), False))

    def _pad_tail(self):
        """Speech stopped mid-frame: send the rest of the frame as silence."""
        frame = self._tail + self.SILENCE * (self.FRAME_BYTES - len(self._tail))
        self.queued_bytes += self.FRAME_BYTES - len(self._tail)
        self._tail = b''
        self._queue_frame(frame)

    def unplayed_seconds(self):
        """Speech not heard yet: queued here, plus sent to the provider but still playing."""
        return self.queued_bytes / self.bytes_per_second + max(0.0, self.play_until - self.clock())

    def playing(self):
        return self.play_until > self.clock()

    def flush(self):
        """Drop speech the model has stopped saying; the caller also clears the provider."""
        self._trace('flush', dropped=len(self.queue))
        self.queue.clear()
        self._sent.clear()
        self._next = None
        self._tail = b''
        self._mark_owed = False
        self.queued_bytes = 0
        self.play_until = self.clock()
        self.speech_until = min(self.speech_until, self.play_until)
        self.played_marks = self.sent_marks
        self._continuous = False
        self._ready.clear()
        self._drained.set()

    def mark_played(self, name):
        try:
            self.played_marks = max(self.played_marks, int(str(name).rsplit('-', 1)[-1]))
        except ValueError:
            return
        if (self.played_marks >= self.sent_marks and not self.queue and not self._tail
                and not self._mark_owed):
            self._drained.set()

    async def drained(self, timeout=DRAIN_TIMEOUT):
        try:
            await asyncio.wait_for(self._drained.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def speech_pending(self):
        """Speech not heard yet: queued here, held, or sent and still playing. Silence is not."""
        if self.clock() < self.speech_until:
            return True
        if self._next is not None and _is_speech(self._next[0]):
            return True
        if self._tail and frame_level_db(self._tail) >= SILENT_FRAME_DB:
            return True
        return any(_is_speech(payload) for payload, _last in self.queue)

    async def speech_finished(self, timeout=DRAIN_TIMEOUT, poll=0.05):
        """Wait until what the assistant said has been heard (or everything sent has played)."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self.speech_pending() and not self._drained.is_set():
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(poll)
        return True

    async def _send_mark(self):
        """Ask the provider to say when everything sent so far has played."""
        self.sent_marks += 1
        self._mark_owed = False
        self._last_mark = self.clock()
        await self._send({'event': 'mark', 'mark': {'name': f'out-{self.sent_marks}'}})
        self._trace('mark')

    async def _cushioned(self, size):
        """Nothing is playing: wait until `cushion` seconds have arrived, or for that long.

        False when a pause or flush took the held frame meanwhile.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.cushion
        while self.queued_bytes / self.bytes_per_second < self.cushion:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            self._ready.clear()
            try:
                await asyncio.wait_for(self._ready.wait(), remaining)
            except asyncio.TimeoutError:
                break
            if self._next is None:
                return False
        return self._next is not None

    async def run(self):
        while True:
            starved = False
            while not self.queue:
                starved = True
                self._ready.clear()
                if self._tail or self._mark_owed:
                    try:
                        await asyncio.wait_for(self._ready.wait(),
                                               self.TAIL_WAIT if self._tail else self.MARK_IDLE)
                    except asyncio.TimeoutError:
                        if self._tail:
                            self._pad_tail()
                        else:  # audio stopped arriving: say when what was sent has played
                            await self._send_mark()
                    continue
                await self._ready.wait()
            payload, last = self._next = self.queue.popleft()
            size = len(base64.b64decode(payload))
            if self.play_until <= self.clock() and not await self._cushioned(size):
                continue  # flushed while gathering the cushion
            self.queued_bytes = max(0, self.queued_bytes - size)
            seconds = size / self.bytes_per_second
            now = self.clock()
            ahead = self.play_until - now
            if ahead > self.lead:
                await self.sleep((ahead - self.lead) / getattr(self.clock, 'rate', 1.0))
                if self._next is None:  # flushed meanwhile, which took this frame
                    continue
                now = self.clock()
            self._next = None
            silent = frame_level_db(base64.b64decode(payload)) < SILENT_FRAME_DB
            waiting = max(0.0, self.play_until - now) + self.queued_bytes / self.bytes_per_second
            if silent and waiting > self.most:
                self.stretch['trimmedMs'] += int(seconds * 1000)  # a pause, shortened
                self._trace('trim')
                continue
            late = now - self.play_until
            if self._continuous and self.GAP_MIN <= late <= self.GAP_MAX:
                self.gaps['count'] += 1
                self.gaps['totalMs'] += int(late * 1000)
                self.gaps['starved'] += int(starved)
                self.gaps['audible'] += int(not silent)
            await self._send({'event': 'media', 'media': {'payload': payload}})
            starts = max(now, self.play_until)
            self._trace('send', ahead=round(starts - now, 4), queued=len(self.queue),
                        silent=silent)
            self._sent.append((payload, last, starts))
            while self._sent and self._sent[0][2] + 0.02 < now:
                self._sent.popleft()
            self.play_until = starts + seconds
            if not silent:
                self.speech_until = self.play_until
            self._continuous = True
            self._mark_owed = True
            if silent and self.play_until - now < self.target:
                # Below the target: 20 ms of silence next, so this pause and the reserve grow.
                self.queue.appendleft((self.SILENT_FRAME, last))
                self.queued_bytes += self.FRAME_BYTES
                self.stretch['addedMs'] += int(self.FRAME_BYTES / self.bytes_per_second * 1000)
            elif (silent and not self.queue and not self._tail
                  and (self._last_mark is None or now - self._last_mark >= self.MARK_EVERY)):
                await self._send_mark()


def _is_speech(payload):
    """A queued frame (base64 mu-law) is speech rather than a pause."""
    try:
        return frame_level_db(base64.b64decode(payload)) >= SILENT_FRAME_DB
    except ValueError:
        return False


def _same_number(a, b):
    """Two phone numbers are the same, however they were written."""
    if not a or not b:
        return False
    try:
        return normalize_phone(str(a)) == normalize_phone(str(b))
    except ValueError:
        return False


def _error_code(error):
    return getattr(error, 'code', None) or type(error).__name__


def voicemail_max_seconds(env):
    """SMITLINE_VOICEMAIL_MAX_SECONDS: how long after a voicemail prompt the call hangs up at the
    latest. 0 turns this off; a value that is not a number of seconds keeps the default."""
    value = str((env or {}).get('SMITLINE_VOICEMAIL_MAX_SECONDS') or '').strip()
    try:
        seconds = float(value) if value else VOICEMAIL_MAX_SECONDS
    except ValueError:
        return VOICEMAIL_MAX_SECONDS
    return seconds if math.isfinite(seconds) and seconds >= 0 else VOICEMAIL_MAX_SECONDS


class PhoneSession(MenuMixin, HoldMixin, OwnerLegMixin, ReplyMixin, GoodbyeMixin, VoicemailMixin):
    """One phone call bridged to GPT-Live. Its audio passes through here, so it can wait on hold
    with the voice switched off (phone_hold.py) and connect the owner's phone (phone_owner.py)."""

    # Whether the other side may be a voicemail (its greeting and beep end the call); not on a
    # meeting's phone line (dial_in.py), whose "say your name after the tone" is a bridge's.
    voicemail_possible = True
    # The call's audio passes through here (not direct SIP): the owner's phone can be connected.
    relays_audio = True

    def __init__(self, line, ctx, *, api_key, twilio, from_number, token, inbound=False,
                 recording=False, owner_phone=None):
        self.line = line
        self.ctx = ctx
        self.brief = ctx.brief
        self.api_key = api_key
        self.twilio = twilio
        self.from_number = from_number
        self.token = token
        self.inbound = inbound
        # Both sides of the call as they pass, for the owner listening in (G.711 mu-law, 8 kHz).
        self.tap = AudioTap('mulaw', 8000)
        self.recorder = None  # CallRecorder while a recorded call runs
        # Requests to the agent that started the call, when its brief says what it can do.
        self.desk = (RequestDesk(self.brief.on_behalf_of, limit=MAX_REQUESTS['phone'])
                     if getattr(self.brief, 'can_do', None) else None)
        # Requests the voice says it passed on without asking its backend (call_requests.py).
        self.claims = ClaimWatch(self.desk) if self.desk is not None else None
        # Calling the owner's own phone: their assistant, so no introduction or disclosure.
        self.calling_owner = False
        self.recording = recording
        self.owner_phone = owner_phone
        self.call_sid = None
        self.stream_sid = None
        self.ws = None
        self.public_base = None     # the address the provider sends this call's audio to
        self.live = None
        self.pacer = None
        self.joiner = UtteranceJoiner()
        self._line_task = None  # writes the last line once who said it has finished (_write_line)
        self.connected = asyncio.Event()
        self.finished = asyncio.Event()
        self.canceled = False
        self.end_reason = None
        self.error_detail = None
        self.phone_seconds = None
        self.backend_tokens = {'input': 0, 'cached': 0, 'output': 0, 'webSearches': 0}
        self.backend_steps = BackendSteps()
        self.backend_model = None
        self.voice_model = None  # the GPT-Live model of its voice sessions (config)
        self.disclosed = asyncio.Event()  # the agent said it is an AI acting for the owner
        self._reminders = 0  # how often it was asked to, after someone cut in before it had
        self._reminded_at = 0.0
        self._over_voice = False  # they started talking while the voice was heard
        self._cut_in = False  # and went on for longer than a murmur, or the voice stopped for them
        self.greet_name = None  # the owner's first name for the hello, on a call to their own phone
        self.other_name = None  # the other side's full name, when the profile or brief knows it
        self._agent_said = ''  # everything the agent has said (not a hello that was talked over)
        self._agent_written = 0  # how much of it was a line of the transcript when it went quiet
        self._opening_ms = None  # when its hello began, in the transcript's time
        self._opening_out = None  # seconds of audio since then: queued, or played
        self._agent_turn = ''  # what it has said in its current turn
        self.heard_other = asyncio.Event()
        self.last_output_at = None
        self._other_spoke_at = None
        self._speech_out_at = None  # when GPT-Live last sent speech (not its streamed silence)
        self._words_out_at = None  # and a word of what it says, which comes a moment before
        self._yield_watch = None
        self._hangup_yields = 0
        self.stats = {'interruptionsFollowed': 0, 'talkedOver': 0, 'hangupsYielded': 0}
        self.detector = SpeechDetector()
        self._hello_heard = asyncio.Event()  # they finished their first words (heard locally)
        self._trace = None  # SMITLINE_AUDIO_TRACE=1: timing of audio events, for diagnosis
        self._trace_start = None
        self.last_activity = None
        self.started_at = None
        self.stream_ended_at = None
        self._hanging_up = False
        self._closing_stream = False
        self._tasks = set()
        self._hangups = set()
        self._pending_hangup = None
        self._accept_done = asyncio.Event()
        self._accepted = None
        # The agent's latest turn, and what they said after its goodbye (see _after_goodbye).
        self._agent_latest = ''
        self._last_speaker = None
        self._unanswered = 0  # turns of ours in a row with no words from them
        self._agent_spoke_at = None
        # Answers waiting for a pause to be told (_tell_at_pause): what the voice said since each came.
        self._telling = {}
        # At a voicemail (see _after_voicemail): when its prompt was heard, when the call must end
        # by (SMITLINE_VOICEMAIL_MAX_SECONDS), whether the agent has spoken since (its message),
        # and what the other side has said once that was heard.
        self._voicemail_at = None
        self._voicemail_deadline = None
        self._voicemail_message = False
        self._said_after_message = ''
        # The other side's recent words, across the agent's, and whether they were a voicemail.
        self._other_recent = ''
        self.voicemail_heard = False
        # A person on the other side has spoken: not only a voicemail or call-screening prompt.
        self.person_heard = False
        self._other_turn = ''  # the other side's words since they last started talking
        # Phone menus (briefs with phoneMenus): one run of keys at a time, and while it plays,
        # neither the voice nor the other side's talking interrupts it.
        self._keys_lock = asyncio.Lock()
        self.keying = False
        # Voice sessions: across a hold the voice is switched off and on (phone_hold.py), so the
        # session in use is kept with its context manager, and closed ones count their seconds.
        self._live_manager = None
        self._voice_closed_seconds = 0
        self._voice_config = None  # of the session being started, until it has been tried again
        self._voice_start_by = 0.0
        self._init_hold()
        self._init_menu()
        self._init_owner()
        self._init_reply()
        self._init_goodbye()
        self._init_voicemail()

    # Configuration -------------------------------------------------------

    def config(self, resume_note=None):
        """The goal leads (voice instructions); background is reference (starting context for
        the voice, in full for the backend). See briefing.py. A voice started again after a hold
        (resume_note) also starts with the call so far and why it woke (phone_hold.py)."""
        env = self.line.environ()
        profile = self.ctx.profile()
        # The brief can name the person; otherwise the profile may know the number.
        contact = self.brief.contact or contact_for(profile, self.brief.to)
        # Their name, in full, says who asked when they ask the agent something. The hello names
        # nobody but the owner: the name may be a business's (phone_prompts.GREETING).
        self.other_name = contact_name(contact)
        self.greet_name = None
        session = self.brief.session_context
        owner = self.brief.on_behalf_of
        self.calling_owner = (not self.inbound and not self.brief.rehearsal and _same_number(
            owner_settings(self.ctx, env).get('SMITLINE_OWNER_PHONE'), self.brief.to))
        if self.calling_owner:
            self.greet_name = greeting_name({'name': owner})
            self.other_name = contact_name({'name': owner})
            # They know who is calling: there is no disclosure to check, remind, or report.
            self.disclosed.set()
        notes = voice_notes(profile, contact, session, owner)
        self.backend_model = env.get('SMITLINE_PHONE_BACKEND_MODEL') or DEFAULT_BACKEND_MODEL
        self.voice_model = live_model(env)
        hold = self.can_hold()
        menus = self.works_menus()
        self._menu_background = backend_background(profile, contact, session, owner)
        seed = voice_input(notes)
        if resume_note:
            seed = resume_input(seed, self.ctx.transcript, resume_note)
        return session_config(
            instructions=voice_instructions(self.brief, inbound=self.inbound,
                                            recording=self.recording, contact=contact,
                                            has_notes=bool(notes),
                                            boundaries=(profile or {}).get('boundaries') or (),
                                            calling_owner=self.calling_owner, hold=hold,
                                            menus_handled=menus),
            audio_format=PCMU8,
            voice=self.brief.voice or default_voice(owner_settings(self.ctx, env)),
            delegation=delegation_config(
                self.brief, model=self.backend_model,
                web_search=env.get('SMITLINE_PHONE_WEB_SEARCH') == '1', inbound=self.inbound,
                background=self._menu_background, hold=hold, menus_handled=menus),
            seed_input=seed,
            model=self.voice_model,
        )

    # Bookkeeping ---------------------------------------------------------

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _start_hangup(self, reason, *, yield_to_speech=False, disclose=True):
        task = asyncio.create_task(self.hangup(reason, yield_to_speech=yield_to_speech,
                                               disclose=disclose))
        self._hangups.add(task)
        task.add_done_callback(self._hangups.discard)
        return task

    def fail(self, detail):
        """Record why the call broke; the result says so instead of 'nobody spoke'."""
        if self.end_reason in (None, 'hangup', 'remote_hangup'):
            self.end_reason = 'error'
        if self.error_detail is None:
            self.error_detail = detail
            self.ctx.event('call.error', detail=detail)

    # Twilio side ---------------------------------------------------------

    async def _twilio_send(self, message):
        if self.ws is None or self._closing_stream:
            return
        message = dict(message, streamSid=self.stream_sid)
        if message.get('event') == 'media':
            self.tap.push('agent', (message.get('media') or {}).get('payload'))
            self._record('agent', (message.get('media') or {}).get('payload'))
        try:
            await self.ws.send_str(json.dumps(message))
        except Exception:
            pass

    def _record(self, side, payload):
        if self.recorder is None:
            return
        try:
            if side == 'agent':
                self.recorder.agent(payload)
            else:
                self.recorder.other(payload)
        except OSError as error:  # a full disk must not take the call down
            self._finish_recording(error)

    def _finish_recording(self, error=None):
        """Close the call's own recording; the call record gets it when anything was recorded."""
        recorder, self.recorder = self.recorder, None
        if recorder is None:
            return
        try:
            seconds = recorder.close()
        except OSError as close_error:
            error, seconds = error or close_error, 0
        if error is not None:
            self.ctx.event('call.recording_failed', detail=str(error)[:200])
        if seconds:
            self.ctx.recorded(seconds)

    async def run(self, ws, start):
        """Bridge until the call ends; `start` is Twilio's start event."""
        self.ws = ws
        self.stream_sid = start.get('streamSid')
        self.call_sid = self.call_sid or start.get('callSid')
        self.started_at = time.monotonic()
        self.last_activity = self.started_at
        self.connected.set()
        self._stream_started()
        if self.line.environ().get('SMITLINE_AUDIO_TRACE') == '1':
            self._trace, self._trace_start = [], time.monotonic()
        # The provider's clock paces the assistant's speech: this computer's may run fast or slow.
        self.provider_clock = ProviderClock()
        self.pacer = OutputPacer(self._twilio_send, clock=self.provider_clock, trace=self._note)
        if self.recording and self.recorder is None:
            try:
                self.recorder = CallRecorder(self.ctx.recording_path())
            except OSError as error:
                self.ctx.event('call.recording_failed', detail=str(error)[:200])
        try:
            live = await self._connect_voice(self.config())
            if live is None:
                await self.hangup('error')
                return
            try:
                await self._bridge(live)
            finally:
                await self._retire_voice()
        finally:
            self.stream_ended_at = time.monotonic()
            self._reply_never_came(self.stream_ended_at)
            if self.holdbook.on_hold:
                self._end_hold('call_ended')  # it ended on hold: the record says how long
            self.tap.close()
            self._finish_recording()
            for speaker, text in self.joiner.flush():
                self.ctx.add_transcript(speaker, text)
                if speaker == 'agent':
                    self._check_disclosure(text)
            self._settle_disclosure()
            for task in list(self._tasks):
                task.cancel()
            if self._hangups:
                await asyncio.wait(list(self._hangups), timeout=5)
            self._write_trace()
            self.finished.set()

    def _stream_started(self):
        """The media stream connected: the person is on the line (a meeting joined by phone waits
        for the bridge to let it in instead, dial_in.DialInSession)."""
        self.ctx.set_status('in_progress')

    def connected_seconds(self):
        """Connected time measured here: from when the media stream connected to its end."""
        if self.started_at is None:
            return None
        ended = self.stream_ended_at if self.stream_ended_at is not None else time.monotonic()
        return max(0, int(ended - self.started_at))

    async def _connect_voice(self, config):
        """Start a GPT-Live session; None (and the call marked failed) when it cannot start."""
        self._voice_config = config
        self._voice_start_by = time.monotonic() + LIVE_CONNECT_TIMEOUT
        try:
            return await self._new_voice(config)
        except Exception as error:
            return await self._voice_did_not_start(error)

    async def _new_voice(self, config):
        manager = self.line.live_factory(self.api_key, config)
        live = await asyncio.wait_for(manager.__aenter__(), self._voice_start_by - time.monotonic())
        self._live_manager = manager
        return live

    async def _voice_did_not_start(self, error):
        """A voice session failed before it started: a new one on the same phone call, once, unless
        OpenAI refused it or the time to start is up. Otherwise None, and the call has failed."""
        config, self._voice_config = self._voice_config, None
        again = (config is not None and worth_retrying(error)
                 and time.monotonic() < self._voice_start_by)
        self._voice_error(error, starting=True, tryingAgain=again)
        if again:
            await self._retire_voice()
            try:
                return await self._new_voice(config)
            except Exception as error:
                return await self._voice_did_not_start(error)
        woken = ' again' if self.asleep else ''
        self.fail(f'The voice session could not start{woken} ({_error_code(error)}).')
        return None

    def _voice_error(self, error, **fields):
        """An error from the voice: its code for the call's record, and what OpenAI said for the
        operator's log only (docs/calls.md). `error` is an exception, or an error event's fields."""
        if isinstance(error, dict):
            code, kind, said = error.get('code') or 'live_error', error.get('type'), error.get('message')
        else:
            code, kind, said = _error_code(error), getattr(error, 'kind', None), str(error)
        self.ctx.event('call.voice_error', code=code)
        ops_log.event(log, logging.WARNING, 'voice error', callId=self.ctx.call_id, code=code,
                      errorType=kind, reason=said or None, **fields)

    async def _voice_on(self):
        """The voice session in use, once it has started. One that fails to start is replaced."""
        while self.live is None or not self.live.started.is_set():
            await asyncio.sleep(0.02)
        return self.live

    async def _retire_voice(self):
        """The voice session in use is over: count its seconds and let it go."""
        live, manager = self.live, self._live_manager
        self.live, self._live_manager = None, None
        if live is not None:
            self._voice_closed_seconds += int(getattr(live, 'usage_seconds', 0) or 0)
        if manager is not None:
            try:
                await manager.__aexit__(None, None, None)
            except Exception:
                pass

    def voice_seconds(self):
        """GPT-Live seconds of every voice session of this call."""
        current = int(getattr(self.live, 'usage_seconds', 0) or 0) if self.live is not None else 0
        return self._voice_closed_seconds + current

    async def _run_voice(self):
        """Read the voice's events. Across a hold the voice is switched off and started again
        (phone_hold.py), so this outlives one session; it returns when the voice is done."""
        while True:
            try:
                await self._read_live()
            except LiveSessionError as error:
                if self._close_reason is None:
                    if self._hanging_up or self.end_reason is not None:
                        return  # the call is over anyway
                    self.live = await self._voice_did_not_start(error)
                    if self.live is None:
                        return
                    continue
            if self._close_reason is None:
                return  # it closed by itself, or with the call
            self._close_reason = None
            await self._retire_voice()
            if not await self._sleep():
                return

    async def _bridge(self, live):
        self.live = live
        voice = asyncio.create_task(self._run_voice(), name='voice')
        ending = [
            asyncio.create_task(self._read_twilio(), name='twilio-in'),
            asyncio.create_task(self._watch(), name='call-watchdog'),
            voice,
        ]
        helpers = [
            asyncio.create_task(self.pacer.run(), name='twilio-out'),
            asyncio.create_task(self._open(), name='call-opening'),
        ]
        done, _pending = await asyncio.wait(ending, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if not task.cancelled() and task.exception():
                self.fail(f'The call broke ({_error_code(task.exception())}).')
        if not voice.done() and self.live is not None and not self.asleep:
            # Close gracefully so session.closed reports final usage.
            await self.live.close()
            try:
                await asyncio.wait_for(asyncio.shield(voice), 5.0)
            except (asyncio.TimeoutError, Exception):
                pass
        for task in ending + helpers:
            task.cancel()
        await asyncio.gather(*ending, *helpers, return_exceptions=True)
        await self._end_owner_leg()
        await self._close_stream()
        if self.error_detail and self.call_sid and not self._hanging_up:
            # The voice side failed while the caller was still on the line.
            await self.hangup('error')

    async def _read_twilio(self):
        from aiohttp import WSMsgType
        async for message in self.ws:
            if message.type != WSMsgType.TEXT:
                if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED,
                                    WSMsgType.ERROR):
                    break
                continue
            try:
                data = json.loads(message.data)
            except ValueError:
                continue
            event = data.get('event')
            if event == 'media':
                media = data.get('media') or {}
                if media.get('track', 'inbound') == 'inbound' and media.get('payload'):
                    payload = media['payload']
                    self.provider_clock.observe(media.get('timestamp'))
                    if self._trace is not None:
                        self._note('in', ts=media.get('timestamp'), seq=data.get('sequenceNumber'))
                    if self._owner_on_line():
                        await self._to_owner(payload)  # the owner talks with them (phone_owner.py)
                    if self.asleep:
                        self._frames.append(payload)  # for the voice when it wakes (phone_hold.py)
                    elif self.live is not None:
                        await self.live.send_audio(payload)
                    self.tap.push('other', payload)
                    self._record('other', payload)
                    if self.holdbook.on_hold:
                        try:
                            self._hear_hold(payload, base64.b64decode(payload))
                        except ValueError:
                            pass
                    await self._hear(payload)
            elif event == 'mark':
                self.pacer.mark_played((data.get('mark') or {}).get('name'))
            elif event == 'stop':
                break
        if self.end_reason is None:
            self.end_reason = 'remote_hangup'

    async def _let_long_greeting_finish(self):
        """A call screener or voicemail greeting pauses mid-message: wait for real quiet."""
        if self.detector.last_speech_ms < OPENING_LONG_WORDS_MS and not self.detector.speaking:
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20.0
        quiet_since = None
        while loop.time() < deadline:
            if self.detector.speaking:
                quiet_since = None
            elif quiet_since is None:
                quiet_since = loop.time()
            elif loop.time() - quiet_since >= OPENING_LONG_QUIET:
                return
            await asyncio.sleep(0.05)

    def _note(self, kind, **data):
        if self._trace is not None:
            self._trace.append({'t': round(time.monotonic() - self._trace_start, 4),
                                'kind': kind, **data})

    def _write_trace(self):
        """Save the trace next to the call record as audio-trace.jsonl (owner-only)."""
        if not self._trace:
            return
        try:
            path = self.ctx.service.store.root / self.ctx.call_id / 'audio-trace.jsonl'
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.writelines(json.dumps(entry) + '\n' for entry in self._trace)
        except (AttributeError, OSError):
            pass

    async def _hear(self, payload):
        """Hear the other person locally: when they start and stop talking (see barge_in.py)."""
        if self.pacer is None:
            return
        try:
            frame = base64.b64decode(payload)
        except ValueError:
            return
        now = time.monotonic()
        change = self.detector.feed(frame, playing=self.pacer.playing())
        if self.detector.speaking:
            self.last_activity = now
        # Hold music? (phone_hold.py) The frame's loudness, which the detector just worked out.
        self._line_sound(self.detector.level > MUSIC_LEVEL_DB, now)
        if change:
            self._note('vad_' + change)
            if change == 'start':
                self._line_began = now
                self._over_voice = self.pacer.speech_pending()
            else:
                self._line_quiet_at = now - self.detector.end_ms / 1000
        if self._over_voice and self.detector.speech_ms >= TURN_MIN_MS:
            self._cut_in = True
        if self.detector.speech_ms >= LISTEN_FIRST_MS:
            self._listen_first()  # they talk over the opening (phone_menu.py)
        if change == 'end':
            self._hello_heard.set()
        if change == 'start' or (change is None and self.detector.speaking):
            # While they talk (or a TV does), each stretch of the model's speech is watched.
            self._maybe_follow_yield(now)
        elif change == 'end' and self.detector.last_speech_ms >= TURN_MIN_MS:
            self._they_finished(now - self.detector.end_ms / 1000)  # timed from there (phone_reply.py)

    # GPT-Live side -------------------------------------------------------

    async def _read_live(self):
        live = self.live
        async for event in live.events():
            if event.get('type') == 'session.output_audio.delta':
                self._output_audio(event)
            elif event.get('type') == 'session.closed' and not live.started.is_set():
                break
            elif self._handle_live_event(event):
                return
        if not live.started.is_set():
            raise LiveSessionError('closed_before_start', str(getattr(live, 'close_reason', None) or ''))
        self._live_ended()

    def _output_audio(self, event):
        if self._old_hello and self._in_old_hello(event):
            return  # the rest of a hello that was talked over (phone_menu.py)
        if self.at_menu:
            self._hold_back(event)  # a menu hears nothing from the voice (phone_menu.py)
            return
        now = time.monotonic()
        self.last_output_at = now
        speech = _is_speech(event.get('delta') or '')
        if speech:
            # GPT-Live streams silence between turns: only its speech keeps a call from going quiet.
            self.last_activity = now
            self._speech_out_at = now
            self._opening_out = self._opening_out or 0.0
            if self.holdbook.on_hold:
                self._voice_spoke_on_hold()  # someone picked up (phone_hold.py)
        self._note('delta', bytes=len(event.get('delta') or '') * 3 // 4)
        if self.keying:
            return  # keys are playing: nothing is said over them
        if speech:
            self._voice_replied(now)
        if self.pacer is not None:
            if self._opening_out is not None:
                self._opening_out += len(event['delta']) * 3 // 4 / 8000
            self.pacer.offer(event['delta'])

    def _handle_live_event(self, event):
        """Events every transport handles the same way; True once the session has closed."""
        kind = event.get('type')
        if kind in ('session.input_transcript.delta', 'session.output_transcript.delta'):
            self._transcript(event)
        elif kind == 'response.event':
            self.backend_steps.note(event)
            usage = backend_usage_from(event)
            if usage:
                for key, value in usage.items():
                    self.backend_tokens[key] = self.backend_tokens.get(key, 0) + value
            call = function_call_from(event)
            if call and call['name'] == 'ask_agent' and self.desk is not None:
                self._ask_agent(call)
            elif (call and call['name'] == 'press_keys' and self.brief.phone_menus
                  and not self.inbound):
                self._spawn(self._press_keys(call))
            elif call and call['name'] == 'wait_on_hold' and self.can_hold():
                self._spawn(self._wait_on_hold(call))
            elif call and call['name'] == 'record_do_not_call' and not self.inbound:
                self._record_do_not_call(call)
            elif call and call['name'] == 'end_call':
                # Hanging up needs no tool result or further backend turn.
                reason = call['arguments'].get('reason')
                self.ctx.event('call.end_requested', reason=reason or 'completed')
                if reason in ('voicemail_left', 'voicemail'):
                    self._voicemail_end_asked(call)
                else:
                    self._start_hangup('hangup', yield_to_speech=True)
        elif kind == 'session.instructions.appended':
            self._told_at = time.monotonic()  # the voice has it (phone_menu.py)
        elif kind == 'error':
            # Once the call is over, one only says that something sent to the voice was cut off.
            if not (self._closing_stream or getattr(self.live, 'closing', False)):
                self._voice_error(event.get('error') or {})
        elif kind == 'session.closed':
            reason = event.get('reason')
            if self._close_reason is not None:
                return True  # switched off on purpose (phone_hold.py): the call goes on
            if reason in ('content', 'connection_lost', 'expired'):
                self.fail(f'The voice session closed ({reason}).')
            elif reason == 'remote_hangup':
                self.end_reason = self.end_reason or 'remote_hangup'
            elif self.end_reason is None:
                self.end_reason = 'hangup'
            return True
        return False

    def _ask_agent(self, call):
        """The backend passes a request to the agent; it gets the tool result straight back."""
        if self.claims is not None:
            self.claims.tool_called()
        message, output = self.desk.handle(call['arguments'], asked_by=self.other_name or '',
                                           following=self.ctx.agent_following())
        if message is not None:
            message.pop('seq', None)
            self.ctx.request(message)
        if self.live is not None:
            self._spawn(self.live.submit_function_output(call['call_id'], tool_output(output)))

    def _record_do_not_call(self, call):
        """The person asked not to be called again: on the list now, before the goodbye. The call
        service decides whether this call may (outbound, not a rehearsal); the backend gets the
        answer as its tool result."""
        try:
            listed = self.ctx.record_do_not_call()
        except Exception:
            listed = False
        output = ({'ok': True, 'listed': True} if listed else
                  {'ok': False, 'error': 'The number could not be put on the do-not-call list.'})
        if self.live is not None:
            self._spawn(self.live.submit_function_output(call['call_id'], tool_output(output)))

    async def _press_keys(self, call):
        """The backend presses keys in a phone menu; its tool result says whether they went out. It is
        for the voice that asked: one switched off meanwhile takes nothing more, and the next one reads
        in the call so far which keys were pressed (phone_hold.resume_input)."""
        live = self.live
        try:
            keys = menu_keys(call['arguments'].get('keys'))
        except ValueError as error:
            output = {'ok': False, 'error': str(error)}
        else:
            # A backup when Smitline works the menus itself, and checked first (phone_menu.py).
            output = await (self._backup_press(keys) if self.works_menus() else self._press(keys))
        if live is not None:
            await live.submit_function_output(call['call_id'], tool_output(output))

    async def _press(self, keys):
        """Press `keys` (menu_keys) and record it; what to tell whoever asked for them."""
        shown = shown_keys(keys)
        async with self._keys_lock:
            self.keying = True
            try:
                await self._send_keys(keys)
            except Exception as error:
                self.ctx.event('call.keys_failed', keys=shown, code=_error_code(error))
                return {'ok': False, 'error': 'The keys could not be pressed.'}
            finally:
                self.keying = False
                self.last_activity = time.monotonic()
        self.ctx.event('call.keys_pressed', keys=shown)
        self._write_note(f'Pressed {shown}.')  # only what was really pressed
        return {'ok': True, 'pressed': shown}

    async def _send_keys(self, keys):
        """Press `keys` (menu_keys) on a relayed call. SignalWire takes each key as a dtmf message
        on the media stream. Twilio's stream cannot send DTMF, so its keys play as tones, one key
        at a time: the pacer shortens long silences, which would run the same key twice into one."""
        if self.pacer is not None:  # whatever the voice was saying stops for the keys
            self.pacer.flush()
            await self._twilio_send({'event': 'clear'})
        signalwire = getattr(self.twilio, 'flavor', 'twilio') == 'signalwire'
        for key in keys:
            if key == PAUSE:
                await asyncio.sleep(PAUSE_SECONDS)
            elif signalwire:
                await self._twilio_send({'event': 'dtmf', 'dtmf': {'digit': key}})
                await asyncio.sleep(KEY_GAP_SECONDS)
            else:
                self.pacer.offer(key_payload(key))
                await self.pacer.speech_finished()
                await self.pacer.drained(KEY_GAP_SECONDS)

    async def deliver(self, note):
        """A note about a request, for the voice (call_requests.appends). An answer the person must
        hear (`say`) is also cued at the next pause (_tell_at_pause)."""
        self._menu_told(note.get('text'))
        if self.live is None or self.asleep:
            if self.asleep and not self._hanging_up:
                self._held_notes.append(('deliver', note))  # told when the voice wakes
                return True
            return False
        sent = True
        for kind, text in appends(note):
            sent = await self.live.append(f'session.{kind}.append', text) and sent
        say, request_id = note.get('say'), note.get('request')
        if (sent and isinstance(say, str) and say.strip() and isinstance(request_id, str)
                and request_id not in self._telling):
            self._telling[request_id] = ''
            self._spawn(self._tell_at_pause(request_id, note))
        if note.get('closes') and self.desk is not None:
            self.desk.close(note.get('request'))
        elif note.get('kind') == 'instructions' and self.claims is not None:
            self.claims.awaiting = note.get('request')  # their answer belongs to this request
        return bool(sent)

    async def _tell_at_pause(self, request_id, note):
        """Cue the voice to tell an answer once neither side has been heard for TELL_QUIET seconds,
        unless it has said it by then (call_requests.told), as a meeting does: GPT-Live speaks when
        prompted, so the note alone would wait until they speak again. Gives up after TELL_MAX_WAIT,
        when the note's own rule stands (the next time it speaks). When the call goes on hold first,
        the voice that comes back is given the note (phone_hold._replay)."""
        started = time.monotonic()
        quiet_since = None
        try:
            while not self.finished.is_set() and not self._hanging_up:
                now = time.monotonic()
                if (now - started >= TELL_MAX_WAIT
                        or told(note['say'], self._telling.get(request_id, ''))):
                    return False
                if self.asleep:
                    self._held_notes.append(('deliver', note))
                    return False
                if self._agent_speaking() or self._other_speaking():
                    quiet_since = None
                elif quiet_since is None:
                    quiet_since = now
                elif now - quiet_since >= TELL_QUIET:
                    sent = bool(self.live is not None
                                and await self.live.append('session.commentary.append',
                                                           pause_cue(note['text'])))
                    self.ctx.event('call.answer_cued', request=request_id, sent=sent)
                    return sent
                await asyncio.sleep(TELL_POLL)
            return False
        finally:
            self._telling.pop(request_id, None)

    def _claims_due(self):
        """Pass on a request the voice said it passed on, when its backend never did."""
        if self.claims is None:
            return
        message = self.claims.due(asked_by=self.other_name or '',
                                  following=self.ctx.agent_following())
        if message is not None:
            message.pop('seq', None)
            self.ctx.request(message)

    def _live_ended(self):
        if self._close_reason is not None:
            return  # switched off on purpose (phone_hold.py)
        if self.end_reason is None:
            self._voice_error({'code': 'connection_lost'})
            self.fail('The voice connection was lost during the call.')

    def _transcript(self, event):
        now = time.monotonic()
        source = 'other' if 'input_transcript' in event['type'] else 'agent'
        if source == 'agent' and self._old_hello:
            self._new_words.append(event)  # of its new hello, when that is next (phone_menu.py)
            return
        if source == 'agent' and self.at_menu:
            self._hold_back(event)
            return
        delta = event.get('delta') or ''
        if source == 'agent' and any(letter.isalnum() for letter in delta):
            self._words_out_at = now  # its turn has begun (phone_reply.py); a late full stop is no word
        if source == 'agent' and self._telling:
            for request_id in self._telling:  # an answer waiting for a pause: was it said?
                self._telling[request_id] += delta
        if delta.strip():
            self.last_activity = now
            if source == 'other':
                self._unanswered = 0  # words back: whatever we said was answered
            else:
                if (self._last_speaker != 'agent' or self._agent_spoke_at is None
                        or now - self._agent_spoke_at > AGENT_TURN_GAP_SECONDS):
                    self._unanswered += 1  # a new turn of ours
                self._agent_spoke_at = now
        if source == 'other' and delta.strip():
            self.heard_other.set()
            self._other_spoke_at = now
            self._heard_words(delta, now)  # a hold queue or a person? (phone_hold.py)
            self._remind_opening()  # they cut in: had it said that it is an AI?
            self._answer_soon()  # and does the voice answer them? (phone_reply.py)
        if source == 'agent':
            if self._opening_ms is None:
                self._opening_ms = event.get('start_ms')
            self._agent_said += delta
            self._agent_turn += delta
        if delta.strip():
            if source == 'agent':
                self._agent_latest = (self._agent_latest + delta if self._last_speaker == 'agent'
                                      else delta)
            else:
                if self._last_speaker != 'other':
                    self._other_turn = ''
                self._other_turn += delta
                gap = '' if self._last_speaker == 'other' else ' '
                self._other_recent = (self._other_recent + gap + delta)[-200:]
                if (self.voicemail_possible and not self.voicemail_heard
                        and voicemail_prompt(self._other_recent)):
                    if self.leaves_no_message():
                        self._suspect_voicemail()  # is it one? (phone_voicemail.py)
                    else:
                        self._voicemail_answered()
            if source == 'agent' and self._last_speaker == 'other':
                self._person_spoke()  # their turn is over: was it a person?
            self._last_speaker = source
            # Was it the last of it? (phone_goodbye.py)
            self._goodbye_words(source, delta, event.get('start_ms'), event.get('end_ms'))
            if self.voicemail_heard:
                self._voicemail_words(source, delta)
        if self.claims is not None:
            self.claims.heard(source, delta)
        for speaker, text in self.joiner.add(source, delta, event.get('start_ms'), event.get('end_ms')):
            self.ctx.add_transcript(speaker, text)
            if speaker == 'agent':
                self._check_disclosure(text)
                self._agent_turn = delta if source == 'agent' else ''
        if source == 'agent' and self.joiner.speaker == 'agent':
            self._check_disclosure(self._agent_turn)
        if self._line_task is not None and not self._line_task.done():
            self._line_task.cancel()
        self._line_task = self._spawn(self._write_line(source))

    async def _write_line(self, source):
        """`source` has said no more for a while: what it said is a line of the transcript now."""
        await asyncio.sleep(AGENT_LINE_QUIET if source == 'agent' else OTHER_LINE_QUIET)
        if self.joiner.speaker != source:
            return
        for speaker, text in self.joiner.flush():
            self.ctx.add_transcript(speaker, text)
            if speaker == 'agent':
                self._check_disclosure(text)
                self._agent_turn = ''
                self._agent_written = len(self._agent_said)
        self.joiner.last_end = None  # what it says next is a new line, whatever its timing says

    def _maybe_follow_yield(self, heard_at):
        """The other person started talking: watch whether GPT-Live stops for them.

        Only the model decides (see YIELD_GAP). Nothing is paused or dropped because the line
        got loud: background talk, a TV or a "mhm" that the model talks through plays on.
        """
        if self.pacer is None or self.keying or self._hanging_up:
            return
        if self._yield_watch is not None and not self._yield_watch.done():
            return
        if self._speech_out_at is None or heard_at - self._speech_out_at > YIELD_ACTIVE:
            return  # the model had already finished: nothing it could stop
        if not self.pacer.speech_pending():
            return
        self._yield_watch = self._spawn(self._follow_yield(heard_at))

    async def _follow_yield(self, heard_at):
        while True:
            await asyncio.sleep(YIELD_POLL)
            if self.pacer is None or self.keying or self._hanging_up:
                return
            if not self.pacer.speech_pending():
                self.stats['talkedOver'] += 1  # all it said was heard: it did not stop for them
                return
            now = time.monotonic()
            heard_words = self._other_spoke_at is not None and self._other_spoke_at >= heard_at
            if heard_words and now - self._speech_out_at >= YIELD_GAP:
                # It stopped making speech for them: drop what it made that nobody has heard.
                self._note('yield', unplayed_ms=int(self.pacer.unplayed_seconds() * 1000))
                self.pacer.flush()
                await self._twilio_send({'event': 'clear'})
                self.stats['interruptionsFollowed'] += 1
                self._cut_in = self._cut_in or self._line_began > self._reminded_at
                self.ctx.event('call.interrupted')
                return
            if now - heard_at >= YIELD_WINDOW:
                self.stats['talkedOver'] += 1  # it talked on, or it was noise it did not stop for
                return

    def audio_stats(self):
        def spread(values):
            values = sorted(values)
            return {'median': values[len(values) // 2], 'max': values[-1], 'count': len(values)}
        stats = {
            'maxUnplayedMs': int((self.pacer.max_unplayed if self.pacer else 0) * 1000),
            'interruptionsFollowed': self.stats['interruptionsFollowed'],
            'talkedOver': self.stats['talkedOver'],
            'hangupsYielded': self.stats['hangupsYielded'],
        }
        if self.pacer is not None:
            stats['gaps'] = dict(self.pacer.gaps)
            stats['stretch'] = dict(self.pacer.stretch)
            # The provider's clock against this computer's; far from 1 means a drifting clock.
            stats['clockRate'] = round(self.provider_clock.rate, 4)
        if self._reply_times:
            stats['replyDelayMs'] = spread(self._reply_times)
        if self._cues:
            stats['repliesCued'] = self._cues
        return stats

    def _check_disclosure(self, text):
        """Note when the agent says it is an AI acting for NAME, anywhere in the call.

        The opening says who the call is for, why, and that it is their AI assistant.
        GPT-Live cannot be forced to say a fixed sentence, so
        everything the agent says is checked as it is spoken. AI as a topic does not
        count, and the name may come in another sentence ("calling on behalf of Robin").
        """
        if self.disclosed.is_set() or self.inbound:
            return
        if states_ai(text) and names(self._agent_said, self.brief.on_behalf_of):
            self.disclosed.set()
            self.ctx.disclosure = True
            self.ctx.event('call.disclosure', verified=True)

    def _settle_disclosure(self):
        """At the end of an outgoing call the agent spoke on, record a missing disclosure."""
        if self.inbound or self.disclosed.is_set() or not self._agent_spoke():
            return
        self.ctx.disclosure = False
        self.ctx.event('call.disclosure', verified=False)

    def _remind_opening(self):
        """A person cut in before the agent said that it is an AI, which ends its hello: it is asked
        to say so in its next words, not only as the call ends (_disclose_before_ending), and again if
        they cut in on that too. A murmur it talks through ("mm-hmm") is not cutting in: the rest of
        the hello is coming."""
        if (not self._cut_in or self._reminders >= OPENING_REMINDERS or not self._owes_disclosure()
                or not self.person_heard or self.voicemail_heard or self.at_menu or self._machine_on
                or self._hanging_up or len(self._agent_said.split()) < OPENING_WORDS
                or states_ai(self._agent_said)):
            return
        self._reminders += 1
        self._reminded_at = time.monotonic()
        self._over_voice = self._cut_in = False  # until they cut in again
        self._note('ai_reminder')
        self._spawn(self.live.append('session.instructions.append', ai_reminder(self.brief)))

    def _goodbye_cue(self, text):
        return goodbye_cue(self.brief, text, disclosed=self.inbound or self.disclosed.is_set())

    def _agent_spoke(self):
        """The agent has spoken on this call, if only a hello that was talked over."""
        return bool(self._agent_said.strip() or self._cuts)

    def _owes_disclosure(self):
        """An outgoing call the agent has spoken on has not yet said it is an AI. Never on a call
        to the owner's own phone, which counts as disclosed from the start."""
        return not (self.inbound or self.disclosed.is_set() or self.live is None
                    or not self._agent_spoke() or self.finished.is_set())

    async def _disclose_before_ending(self, reason):
        """Before an outgoing call ends, have the agent say it is an AI if it has not yet.

        The hang-up waits a few seconds for it. At a voicemail it is asked for in other words,
        without a goodbye (_hang_up_at_voicemail).
        """
        if reason == 'voicemail' or not self._owes_disclosure():
            return False
        self._note('disclosure_reminder')
        await self.live.append('session.instructions.append', disclosure_reminder(self.brief))
        try:
            await asyncio.wait_for(self.disclosed.wait(), DISCLOSE_BEFORE_END_SECONDS)
        except asyncio.TimeoutError:
            pass
        return True

    async def _open(self):
        """Prompt the opening once the other side speaks, or after a short pause."""
        heard = [asyncio.ensure_future(self.heard_other.wait()),
                 asyncio.ensure_future(self._hello_heard.wait())]
        await asyncio.wait(heard, timeout=OPENING_DELAY, return_when=asyncio.FIRST_COMPLETED)
        for waiter in heard:
            waiter.cancel()
        await self._let_long_greeting_finish()
        if self.asleep:
            return  # already on hold: a voice that wakes is told what to do (phone_hold.py)
        live = await self._voice_on()
        if self.asleep:
            return
        await live.append('session.commentary.append',
                          opening_cue(self.brief, inbound=self.inbound, name=self.greet_name,
                                      recording=self.recording,
                                      calling_owner=self.calling_owner, hold=self.can_hold()))
        self._note('opening_cue')
        await asyncio.Event().wait()

    def talk_seconds(self, now=None):
        """The call's time counted toward maxMinutes: not time on hold (phone_hold.py), nor the
        owner's own talk with them (phone_owner.py)."""
        now = now if now is not None else time.monotonic()
        if self.started_at is None:
            return 0.0
        return max(0.0, now - self.started_at - self.holdbook.seconds(now) - self.owner_seconds(now))

    async def _watch(self):
        limit = self.brief.max_minutes * 60
        warned = prompted = False
        while True:
            await asyncio.sleep(1)
            self._claims_due()
            now = time.monotonic()
            if self._hold_due(now):
                await self._hold_timeout()
                return
            if self._owner_on_line() and self.owner_seconds(now) >= OWNER_MAX_MINUTES * 60:
                await self.hangup('max_duration', disclose=False)
                return
            if self.asleep or self.holdbook.on_hold or self._owner_on_line():
                # Waiting on hold, or the owner talks with them: no prompts, no hang-up for quiet.
                self.last_activity = now
                prompted = False
                continue
            if self.pacer is not None and self.pacer.speech_pending():
                self.last_activity = now  # its speech is still playing
            elapsed = self.talk_seconds(now)
            if not warned and elapsed >= max(limit - WRAP_UP_SECONDS, limit * 0.8):
                warned = True
                if self.live is not None:
                    await self.live.append('session.commentary.append', self._goodbye_cue(
                        'Time is almost up. Wrap up politely and say goodbye.'))
            if elapsed >= limit:
                await self.hangup('max_duration')
                return
            quiet = now - self.last_activity
            if self._unanswered >= UNANSWERED_TURNS and quiet >= SILENCE_PROMPT_SECONDS:
                # Spoken to, checked on, and not a word back: nobody is answering.
                self.ctx.event('call.no_answer_hangup', turns=self._unanswered)
                # Someone may have heard us (a call screener, a person who stayed quiet): the
                # AI disclosure comes first when it has not been said yet.
                await self.hangup('hangup')
                return
            if not prompted and quiet >= SILENCE_PROMPT_SECONDS and not self.at_menu:
                prompted = True
                if self.live is not None:
                    await self.live.append('session.commentary.append',
                                           'Nobody has spoken for a while. Ask if they are still there.')
            elif quiet < SILENCE_PROMPT_SECONDS:
                prompted = False
            if quiet >= SILENCE_END_SECONDS:
                await self.hangup('hangup', disclose=False)  # nobody is there to hear it
                return

    def _agent_speaking(self):
        if self.pacer is not None:
            return self.pacer.speech_pending()
        return (self.last_output_at is not None
                and time.monotonic() - self.last_output_at < SIP_SPEECH_TAIL)

    def _other_speaking(self):
        recently = (self._other_spoke_at is not None
                    and time.monotonic() - self._other_spoke_at < GOODBYE_HEARD_SECONDS)
        return self.detector.speaking or recently

    def _voicemail_answered(self):
        """A voicemail prompt was heard: what the agent says next is its message."""
        self.voicemail_heard = True
        self.ctx.event('call.voicemail_heard')
        if self.at_menu:
            self._spawn(self._leave_menu())
        now = self._voicemail_at = time.monotonic()
        limit = voicemail_max_seconds(self.line.environ())
        self._voicemail_deadline = now + limit if limit else None
        self._voicemail_message = False
        self._said_after_message = ''
        self._spawn(self._after_voicemail(now))

    def _voicemail_words(self, source, delta):
        """At a voicemail, the agent's words are its message. Once it has stopped talking, words
        from the other side beyond thanks or bye, other than another voicemail prompt, mean a
        person or a call screener is there after all: the call is theirs again, and only a new
        prompt makes it a voicemail. What they say over the agent's message does not count: it
        is the end of the greeting transcribed late, or the agent's own echo; a person who picks
        up says something once the agent stops for them."""
        if source == 'agent':
            self._voicemail_message = True
            return
        if not self._voicemail_message or self._agent_speaking():
            return
        self._said_after_message += delta
        if only_closing(self._said_after_message) or voicemail_prompt(self._said_after_message):
            return
        self.voicemail_heard = False
        self._voicemail_at = self._voicemail_deadline = None
        self._other_recent = ''

    async def _after_voicemail(self, heard_at):
        """Hang up at a voicemail after the agent's message, when the model does not.

        The model leaves a message and ends the call with the reason voicemail_left, but on a
        call on 2026-11-02 it said one sentence after the beep and never ended the call: the line
        stayed open, and billed, until the mailbox cut it off two minutes later. So once the
        agent has spoken since the prompt, its speech has been heard, and nobody has said anything
        for VOICEMAIL_QUIET_SECONDS, the call ends exactly as that end_call ends it
        (_hang_up_at_voicemail). At the latest it ends SMITLINE_VOICEMAIL_MAX_SECONDS after the
        prompt, even if the agent is still talking or never spoke. A person answering stops this
        (_voicemail_words)."""
        quiet_since = None
        while not self.finished.is_set():
            await asyncio.sleep(GOODBYE_POLL)
            if not self.voicemail_heard or self._voicemail_at != heard_at:
                return  # a person after all, or a later prompt is watched instead
            if self._hanging_up:
                quiet_since = None  # already ending; if that hang-up gives way, watch again
                continue
            now = time.monotonic()
            if self._voicemail_deadline is not None and now >= self._voicemail_deadline:
                self._start_voicemail_hangup('time_cap')
                return
            if not self._voicemail_message or self._agent_speaking() or self._other_speaking():
                quiet_since = None
                continue
            quiet_since = quiet_since or now
            if now - quiet_since >= VOICEMAIL_QUIET_SECONDS:
                self._start_voicemail_hangup('message_left')
                return

    def _start_voicemail_hangup(self, why, *, end_reason='voicemail'):
        task = asyncio.create_task(self._hang_up_at_voicemail(why, end_reason=end_reason))
        self._hangups.add(task)
        task.add_done_callback(self._hangups.discard)
        return task

    async def _hang_up_at_voicemail(self, why, *, end_reason='voicemail'):
        """End the call at a voicemail: the model's voicemail_left, message_left, time_cap, or
        /end after the agent's message (asked_to_end, which keeps the end reason hangup).

        A voicemail says it is an AI, as every outgoing call does. When the message has not, the
        voice is asked for that one sentence first, and the call ends once it has been heard and
        the line is quiet. The voicemail time cap still wins, and a time_cap hang-up does not wait
        at all. A call to the owner's own phone has no disclosure.

        A call that leaves no message ends here and now, saying nothing."""
        if self._hanging_up:
            return
        self._hanging_up = True
        if self.end_reason is None:
            self.end_reason = end_reason
        if self.leaves_no_message():
            self.voicemail_heard = True
            # What it said since the greeting may be on the recording; a few words are no message.
            since = self._agent_latest.split() if self._last_speaker == 'agent' else ()
            if len(since) < FEW_WORDS:
                self._write_note(NO_MESSAGE_NOTE)
            if len(self._agent_said.split()) < FEW_WORDS:
                self._cuts, self._agent_said = 0, ''  # nobody was talked with: no disclosure to check
            self.ctx.event('call.voicemail_hangup', reason='no_message')
            await self._end_call()
            return
        deadline = self._voicemail_deadline
        if why != 'time_cap':
            in_time = await self._by(deadline, self._let_speech_finish())
            if in_time and self._owes_disclosure():
                self._note('voicemail_disclosure')
                await self.live.append('session.instructions.append', voicemail_disclosure(self.brief))
                in_time = await self._by(deadline, self._disclosure_heard())
            if not in_time:
                why = 'time_cap'
        self._voicemail_event(why)
        await self._end_call()

    async def _disclosure_heard(self):
        """Wait a few seconds for the disclosure, then for it to be heard and the line to go quiet."""
        try:
            await asyncio.wait_for(self.disclosed.wait(), DISCLOSE_BEFORE_END_SECONDS)
        except asyncio.TimeoutError:
            pass
        await self._line_quiet(GOODBYE_QUIET_SECONDS, DRAIN_TIMEOUT)

    async def _line_quiet(self, seconds, limit):
        """Wait until neither side has said anything for `seconds`, for at most `limit` seconds."""
        loop = asyncio.get_running_loop()
        give_up = loop.time() + limit
        quiet_since = None
        while loop.time() < give_up:
            if self._agent_speaking() or self._other_speaking():
                quiet_since = None
            elif quiet_since is None:
                quiet_since = loop.time()
            elif loop.time() - quiet_since >= seconds:
                return True
            await asyncio.sleep(GOODBYE_POLL)
        return False

    @staticmethod
    async def _by(deadline, awaitable):
        """Await it, but only until `deadline` (time.monotonic; None waits as long as it takes).
        False when the deadline cut it short."""
        if deadline is None:
            await awaitable
            return True
        try:
            await asyncio.wait_for(awaitable, max(0.0, deadline - time.monotonic()))
        except asyncio.TimeoutError:
            return False
        return True

    def _voicemail_event(self, why):
        """call.voicemail_hangup: why, and whether the call said it is an AI (left out for calls
        to the owner's own phone and incoming calls, which have no disclosure)."""
        data = {'reason': why}
        if not (self.inbound or self.calling_owner):
            data['disclosed'] = self.disclosed.is_set()
        self.ctx.event('call.voicemail_hangup', **data)

    # Actions -------------------------------------------------------------

    async def hangup(self, reason, *, yield_to_speech=False, disclose=True):
        if self._hanging_up:
            return
        self._hanging_up = True
        if self.at_menu:
            disclose = False  # a menu needs no goodbye, and hears nothing
        requested_at = time.monotonic()
        set_reason = self.end_reason is None
        if set_reason:
            self.end_reason = reason
        await self._let_speech_finish()
        if disclose and await self._disclose_before_ending(reason):
            await self._let_speech_finish()
        if (yield_to_speech and self._hangup_yields < MAX_HANGUP_YIELDS
                and self._other_spoke_at is not None and self._other_spoke_at > requested_at
                and not self.finished.is_set()):
            # They kept talking after the goodbye: stay on the line and let the model answer.
            self._hanging_up = False
            self._hangup_yields += 1
            self.stats['hangupsYielded'] += 1
            if set_reason:
                self.end_reason = None
            self.ctx.event('call.hangup_yielded')
            if self.live is not None:
                await self.live.append('session.instructions.append', HANGUP_YIELDED)
            return
        await self._end_call()

    async def _let_speech_finish(self):
        if self.pacer is not None:
            await self.pacer.speech_finished()

    async def _end_call(self):
        await self._close_stream()
        if self.call_sid:
            try:
                await self.twilio.update_call(self.call_sid, status='completed')
            except Exception:
                pass

    async def _close_stream(self):
        self._closing_stream = True
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass

    async def machine_suspected(self, answered_by):
        """The network guessed that a machine answered. It mistakes call screeners for
        voicemail, so the model, which hears the call, decides; it ends the call with
        the reason voicemail_left only after leaving a message."""
        self.ctx.event('call.machine_suspected', answeredBy=answered_by)
        if self.live is not None:
            # Silent context: an instruction here made the model announce "I'll wait for the beep".
            await self.live.append('session.thinking.append', machine_hint(self.brief))

    async def instruct(self, text, *, silent=False):
        """Guidance acts now; a silent note is context the model uses when it helps."""
        self._menu_told(text)
        if self.live is None or self.asleep:
            if self.asleep and not self._hanging_up:
                self._held_notes.append(('instruct', (text, silent)))  # given when it wakes
                return True
            return False
        kind = 'session.thinking.append' if silent else 'session.instructions.append'
        return await self.live.append(kind, text)

    async def wrap_up(self):
        if self.live is None:
            if self.asleep and not self._hanging_up:
                # On hold, or the owner is talking with them: nobody to say goodbye to.
                self.ctx.event('call.ended_while_away', onHold=self.holdbook.on_hold)
                self._start_hangup('hangup', disclose=False)
                return True
            return False
        if self.voicemail_heard:
            # A voicemail is recording: there is nobody to thank, and a goodbye would only leave a
            # vague message ("just calling about a couple of things"). What is playing finishes.
            if self._voicemail_message and self._owes_disclosure():
                # Its message is on the recording without the AI disclosure: that comes first.
                self._start_voicemail_hangup('asked_to_end', end_reason='hangup')
                return True
            self._voicemail_event('asked_to_end')
            self._start_hangup('hangup', disclose=False)
            return True
        if self.at_menu or not self._person_spoke():
            # Answered, but only by a machine so far (call screening) or by silence: nobody to say
            # goodbye to. In a live test the phone kept ringing through a 12-second goodbye.
            self.ctx.event('call.no_person_hangup')
            # A call screener may have relayed what the voice said: an owed AI disclosure
            # still comes first (one sentence, not a goodbye).
            self._start_hangup('hangup')
            return True
        await self.live.append('session.commentary.append', self._goodbye_cue(
            'You need to end the call now. Thank them and say goodbye.'))
        if self._pending_hangup is None:
            self._pending_hangup = self._spawn(self._delayed_hangup('hangup', 12.0))
        return True

    def _person_spoke(self):
        """Whether a person has spoken on the other side: words that are not a voicemail or call
        screening prompt, counting the turn they are in now."""
        turn = self._other_turn.strip()
        if not self.person_heard and turn and not machine_prompt(turn):
            self.person_heard = True
            self.ctx.event('call.person_heard')
        return self.person_heard

    async def _delayed_hangup(self, reason, seconds):
        await asyncio.sleep(seconds)
        await self.hangup(reason)

    async def transfer(self):
        if not self.owner_phone:
            raise NotReady('Set SMITLINE_OWNER_PHONE to transfer calls to your phone.')
        if self._pending_hangup is not None:
            # The goodbye's hang-up is off: wait until it really is, before anything else.
            pending, self._pending_hangup = self._pending_hangup, None
            pending.cancel()
            await asyncio.wait([pending])
        if self.relays_audio:
            # Ring the owner first; pressing 1 connects them, else the voice carries on.
            if self._owner_on_line():
                return {'transferred': True, 'connected': True}
            ringing = await self.ring_owner('transfer')
            leg = self.owner_leg or {}
            if not ringing and leg.get('state') not in ('ringing', 'answering'):
                return {'transferred': False, 'ringing': False, 'reason': leg.get('state') or 'unavailable'}
            return {'transferred': False, 'ringing': True}
        if self.live is not None:
            await self.live.append(
                'session.commentary.append',
                f'Tell them briefly that you are connecting them with {self.brief.on_behalf_of} now.')
        await asyncio.sleep(1.0)
        await self._let_speech_finish()
        await self._hand_over()
        self.end_reason = 'transferred'
        self.ctx.event('call.transferred')
        return {'transferred': True}

    async def _hand_over(self):
        """Redirect the provider's call leg to the owner's phone."""
        fallback = (f'Sorry, I could not reach {self.brief.on_behalf_of} right now. '
                    'They will get back to you. Goodbye.')
        await self.twilio.update_call(
            self.call_sid, twiml=dial_twiml(self.owner_phone, self.from_number, fallback=fallback))


class SipPhoneSession(PhoneSession):
    """A call whose audio flows between the provider and OpenAI; this side only steers.

    The sideband carries call progress, transcripts, backend tool calls, and commands.
    Everything about the conversation (opening, disclosure check, hang-up rules, time
    limits, results) is shared with the relayed PhoneSession. The audio never passes through
    here, so it cannot wait on hold with the voice off, and a transfer hands the call over blind.
    """

    hold_possible = False
    relays_audio = False

    def __init__(self, line, ctx, *, api_key, client, from_number, twilio=None, owner_phone=None,
                 bridged=False):
        super().__init__(line, ctx, api_key=api_key, twilio=twilio, from_number=from_number,
                         token=secrets.token_urlsafe(24), recording=False, owner_phone=owner_phone)
        self.client = client
        self.bridged = bridged
        # The audio flows between the provider and OpenAI, never through here.
        self.tap = None
        self.session_id = None
        self.answered_at = None
        self.incoming = asyncio.get_running_loop().create_future()

    def config(self):
        return sip_session(super().config())

    async def run_sip(self, session_id, *, answered=False):
        """Steer the call until the session closes."""
        self.session_id = session_id
        self.ctx.link(liveSessionId=session_id)
        manager = self.line.sideband_factory(self.api_key, session_id)
        try:
            live = await asyncio.wait_for(manager.__aenter__(), LIVE_CONNECT_TIMEOUT)
        except Exception as error:
            self._voice_error(error, starting=True)
            self.fail(f'The call control channel could not connect ({_error_code(error)}).')
            await self._end_call()
            self.finished.set()
            return
        self.live = live
        reader = asyncio.create_task(self._read_live(), name='sip-sideband')
        try:
            if answered:
                self._answered()
            else:
                self._spawn(self._ring_watch())
            limit = RING_SECONDS + 30 + self.brief.max_minutes * 60 + OVERRUN_SECONDS
            try:
                await asyncio.wait_for(asyncio.shield(reader), limit)
            except asyncio.TimeoutError:
                self.fail('The call ran past its time limit and was ended.')
                await self._end_call()
                try:
                    await asyncio.wait_for(asyncio.shield(reader), 15)
                except asyncio.TimeoutError:
                    pass
            except Exception as error:
                self._voice_error(error)
                self.fail(f'The call broke ({_error_code(error)}).')
                await self._end_call()
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            await manager.__aexit__(None, None, None)
            for speaker, text in self.joiner.flush():
                self.ctx.add_transcript(speaker, text)
                if speaker == 'agent':
                    self._check_disclosure(text)
            self._settle_disclosure()
            for task in list(self._tasks):
                task.cancel()
            if self._hangups:
                await asyncio.wait(list(self._hangups), timeout=5)
            if self.answered_at is not None and self.phone_seconds is None:
                self.phone_seconds = int(time.monotonic() - self.answered_at)
            self.finished.set()

    async def _read_live(self):
        async for event in self.live.events():
            kind = event.get('type')
            if kind == 'transport.ringing':
                self.ctx.set_status('ringing')
            elif kind == 'transport.answered':
                self._answered()
            elif kind == 'transport.failed':
                self._transport_failed(event)
            elif kind == 'session.output_audio.delta':
                self._output_audio(event)  # a reflected copy: timing only
            elif kind == 'session.input_audio.append':
                continue  # reflected caller audio
            elif self._handle_live_event(event):
                return
        self._live_ended()

    def _answered(self):
        if self.answered_at is not None:
            return
        now = time.monotonic()
        self.answered_at = self.started_at = self.last_activity = now
        self.connected.set()
        self.ctx.set_status('in_progress')
        self._spawn(self._watch())
        self._spawn(self._open())

    def _transport_failed(self, event):
        error = event.get('error') or {}
        message = str(error.get('message') or error.get('code') or 'the call could not be placed')
        self.ctx.event('call.transport_failed', code=error.get('code') or 'call_error')
        lowered = message.lower()
        if 'busy' in lowered:
            self.end_reason = self.end_reason or 'busy'
        elif any(word in lowered for word in ('no answer', 'no_answer', 'not answered', 'timeout')):
            self.end_reason = self.end_reason or 'no_answer'
        else:
            self.fail(f'The call could not be placed: {message}.')
        self._spawn(self._end_call())

    async def _ring_watch(self):
        await asyncio.sleep(RING_SECONDS + 15)
        if self.answered_at is None:
            self.end_reason = self.end_reason or 'no_answer'
            await self._end_call()

    async def _let_speech_finish(self):
        """OpenAI plays the speech; wait until its reflected copy has gone quiet."""
        deadline = time.monotonic() + DRAIN_TIMEOUT
        while time.monotonic() < deadline:
            if self.last_output_at is None or time.monotonic() - self.last_output_at >= SIP_SPEECH_TAIL:
                return
            await asyncio.sleep(0.1)

    async def _send_keys(self, keys):
        """OpenAI sends the keys on the SIP call itself, one transport.dtmf.send per key."""
        for key in keys:
            if key == PAUSE:
                await asyncio.sleep(PAUSE_SECONDS)
                continue
            if not await self.live.send({'type': 'transport.dtmf.send', 'event': key}):
                raise RuntimeError('the voice session did not take the key')
            await asyncio.sleep(KEY_GAP_SECONDS)

    async def _end_call(self):
        if self.session_id:
            try:
                await self.client.hangup(self.session_id)
            except Exception:
                pass
        if self.bridged and self.call_sid:
            try:
                await self.twilio.update_call(self.call_sid, status='completed')
            except Exception:
                pass

    async def _hand_over(self):
        if self.bridged and self.call_sid:
            return await super()._hand_over()
        await self.client.refer(self.session_id, f'tel:{self.owner_phone}')

    def accept_incoming(self, session_id):
        """The provider handed the call to OpenAI: accept it with this call's configuration."""
        if self.incoming.done():
            return False
        self.incoming.set_result(None)  # claimed: webhook retries are ignored from here on
        self._accepting = self._spawn(self._accept(session_id))
        return True

    async def _accept(self, session_id):
        try:
            await self.client.accept(session_id, sip_session(super().config(), accept=True))
        except Exception as error:
            self._voice_error(error, starting=True)
            self.fail(f'OpenAI did not take the call ({_error_code(error)}).')
            self._accepted = None
        else:
            self._accepted = session_id
        self._accept_done.set()


class PhoneLine:
    channel = 'phone'

    def __init__(self, *, public_url, environ, twilio_factory=None, live_factory=None,
                 status_grace=5.0, public_available=None, connect_timeout=CONNECT_TIMEOUT,
                 sip_client_factory=None, sideband_factory=None, hold_listener_factory=None,
                 hold_judge_factory=None, menu_guide_factory=None):
        """public_url: async callable returning the https base URL Twilio can reach.
        hold_listener_factory(environ): the listener a call on hold uses (default
        hold_listener.HoldListener.create); hold_judge_factory(api_key, model): what tells a hold
        queue or a person from the line's words (default hold_judge.HoldJudge). See phone_hold.py."""
        self._find_public_url = public_url
        self._public_available = public_available
        self.environ = environ
        self.twilio_factory = twilio_factory or client_for
        self.hold_listener_factory = hold_listener_factory
        self.hold_judge_factory = hold_judge_factory
        self.menu_guide_factory = menu_guide_factory  # (api_key, model): phone_menu.MenuGuide
        self.live_factory = live_factory or (lambda key, config: LiveSession(key, config))
        self.sip_client_factory = sip_client_factory or (lambda key: LiveSipClient(key))
        self.sideband_factory = sideband_factory or (lambda key, session_id: LiveSideband(key, session_id))
        self.status_grace = status_grace
        self.connect_timeout = connect_timeout
        self.gateway_ready = True
        self.sessions = {}

    def ready(self, hooks, owner, brief):
        hooks.credentials(owner, 'openai')
        hooks.credentials(owner, 'twilio')
        mode = hooks.credentials(owner, 'sip')['mode']
        if brief.record and mode != 'relay':
            raise CallRefused('recording_unavailable', 'Recording a call needs '
                              'SMITLINE_PHONE_AUDIO=relay; calls over direct SIP cannot be '
                              'recorded yet.')
        if getattr(brief, 'connect_owner', False):
            from call_hooks import owner_settings as hooks_owner_settings
            if not hooks_owner_settings(hooks, owner).get('SMITLINE_OWNER_PHONE'):
                raise CallRefused('owner_phone_missing', 'connectOwner rings your own phone: set '
                                  'SMITLINE_OWNER_PHONE (verify your phone number) first.')
            if mode != 'relay':
                raise CallRefused('connect_owner_unavailable', 'connectOwner needs '
                                  'SMITLINE_PHONE_AUDIO=relay; calls over direct SIP cannot '
                                  'connect your phone yet.')
        if mode == 'sip':
            return  # OpenAI dials out: nothing on this computer has to be reachable
        if not self.gateway_ready:
            raise CallRefused('gateway_unavailable', 'The phone gateway could not start; see the '
                              'daemon log. Set SMITLINE_GATEWAY_PORT to a free port.')
        if self._public_available is not None and not self._public_available():
            raise CallRefused('no_public_url', 'Twilio cannot reach this computer. Set '
                              'SMITLINE_PUBLIC_URL, or install cloudflared or Docker for a '
                              'quick tunnel.')

    async def preflight(self, hooks, owner, brief):
        """For a brief check: whether the provider can reach this computer right now, in words
        (None when it can). Starts the quick tunnel if none is running, so it also warms it up
        for the call. Only for a brief that ready() accepts."""
        from tunnel import TunnelError
        if hooks.credentials(owner, 'sip')['mode'] == 'sip':
            return None
        try:
            await self._public_url()
        except TunnelError as error:
            return str(error)
        return None

    async def _public_url(self):
        """Where the phone provider reaches this computer. While a call's audio comes in through an
        address, that address works and is not checked again: a quick tunnel that fails its check is
        replaced, which would cut the call off."""
        for session in self.sessions.values():
            base = getattr(session, 'public_base', None)
            if base and session.connected.is_set() and not session.finished.is_set():
                return base
        return await self._find_public_url()

    def _recording(self, ctx):
        """Record this call: the brief asked for it, or the owner's SMITLINE_RECORD_CALLS=1
        records every call."""
        settings = owner_settings(ctx, self.environ())
        return bool(ctx.brief.record) or settings.get('SMITLINE_RECORD_CALLS') == '1'

    async def recording_audio(self, credentials, record, fmt):
        """The call's recording from the provider, as (bytes, content type).

        WAV keeps the two sides of the call on separate channels; MP3 mixes them into one.
        """
        from urllib.parse import urlsplit
        from twilio_client import API_BASE
        creds = credentials('twilio')
        url = str((record.get('recording') or {}).get('url') or '')
        target = urlsplit(url)
        # The account credentials only ever go to the provider's own API host.
        if target.scheme != 'https' or target.hostname != urlsplit(creds.get('apiBase') or API_BASE).hostname \
                or '/Recordings/' not in target.path:
            raise NotReady("this call's recording is not on your phone provider's API")
        base = url[:-4] if url.endswith(('.mp3', '.wav')) else url
        return await self.twilio_factory(creds).download(f'{base}.{fmt}')

    def session(self, call_id):
        return self.sessions.get(call_id)

    def claim(self, call_id, token):
        """Match a Twilio stream to the session waiting for it."""
        session = self.sessions.get(call_id)
        if session is None or isinstance(session, SipPhoneSession):
            return None
        if not secrets.compare_digest(session.token, token or ''):
            return None
        if session.connected.is_set() or session.canceled or session.finished.is_set():
            return None
        return session

    def _owner_session(self, call_id):
        session = self.sessions.get(call_id)
        if session is None or not getattr(session, 'relays_audio', False):
            return None
        return session

    def claim_owner(self, call_id, token):
        """Match the owner's leg (they pressed 1, phone_owner.py) to its call: its own token."""
        session = self._owner_session(call_id)
        if session is None or not secrets.compare_digest(session.owner_token, token or ''):
            return None
        if session.finished.is_set() or (session.owner_leg or {}).get('state') != 'answering':
            return None
        return session

    def owner_answer(self, call_id, params, base):
        """TwiML for the owner's phone after the whisper (the key they pressed)."""
        from twilio_client import hangup_twiml
        session = self._owner_session(call_id)
        if session is None:
            return hangup_twiml()
        return session.owner_answer_twiml(params, base)

    def on_owner_status(self, call_id, params):
        session = self._owner_session(call_id)
        if session is None:
            return False
        session.on_owner_status(params)
        return True

    async def start(self, ctx):
        # The number was checked when the call was made; it is checked again here, right before
        # it is dialed, so a number put on the do-not-call list meanwhile is never rung.
        check = getattr(ctx, 'do_not_call_refusal', None)
        refusal = None if ctx.brief.rehearsal or check is None else check(ctx.brief.to)
        if refusal is not None:
            return await ctx.refuse(refusal)
        mode = ctx.credentials('sip')['mode']
        if mode == 'sip':
            return await self._start_sip(ctx)
        if mode == 'sip-webhook':
            return await self._start_bridged(ctx)
        return await self._start_relay(ctx)

    def _sip_session(self, ctx, *, bridged=False):
        openai = ctx.credentials('openai')
        phone = ctx.credentials('twilio')
        # The number shown and the phone a transfer rings are the owner's own.
        return SipPhoneSession(
            self, ctx, api_key=openai['apiKey'], client=self.sip_client_factory(openai['apiKey']),
            twilio=self.twilio_factory(phone) if bridged else None,
            from_number=phone['fromNumber'],
            owner_phone=owner_settings(ctx, self.environ()).get('SMITLINE_OWNER_PHONE'),
            bridged=bridged)

    async def _start_sip(self, ctx):
        """OpenAI dials out through the provider's SIP trunk; audio never touches this computer."""
        sip = ctx.credentials('sip')
        session = self._sip_session(ctx)
        self.sessions[ctx.call_id] = session
        try:
            ctx.set_status('connecting')
            if session.canceled:
                return await self._finish(ctx, session)
            trunk = {'provider_url': sip['trunkUrl'],
                     'auth': {'type': 'digest', 'username': sip['username'], 'password': sip['password']},
                     'caller_number': session.from_number}
            try:
                session_id = await session.client.create_outbound(
                    session.config(), destination=ctx.brief.to, trunk=trunk)
            except LiveSipError as error:
                if error.code == 'outbound_sip_not_enabled':
                    # Not enabled for this OpenAI organization yet: relay this call instead.
                    ctx.event('call.sip_unavailable', code=error.code)
                    self.sessions.pop(ctx.call_id, None)
                    return await self._start_relay(ctx)
                session.fail(f'OpenAI could not place the call ({error.code}).')
                return await self._finish(ctx, session)
            ctx.link(fromNumber=session.from_number)
            if session.canceled:
                session.session_id = session_id
                await session._end_call()
            await session.run_sip(session_id)
            return await self._finish(ctx, session)
        finally:
            self.sessions.pop(ctx.call_id, None)

    async def _start_bridged(self, ctx):
        """The provider dials the person, then hands the answered call to OpenAI's SIP address."""
        sip = ctx.credentials('sip')
        session = self._sip_session(ctx, bridged=True)
        self.sessions[ctx.call_id] = session
        try:
            ctx.set_status('connecting')
            base = (await self._public_url()).rstrip('/')
            if session.canceled:
                return await self._finish(ctx, session)
            uri = openai_sip_uri(sip['projectId'], {'X-Smitline-Call': ctx.call_id,
                                                    'X-Smitline-Token': session.token})
            created = await session.twilio.create_call(
                to=ctx.brief.to, from_=session.from_number, twiml=sip_dial_twiml(uri),
                status_callback=f'{base}/twilio/status/{ctx.call_id}', timeout=RING_SECONDS,
                time_limit=ctx.brief.max_minutes * 60 + 90)
            session.call_sid = created.get('sid')
            ctx.link(providerCallSid=session.call_sid, fromNumber=session.from_number)
            if session.canceled:
                await self._cancel_remote(session)
                return await self._finish(ctx, session)
            # The webhook route calls on_sip_incoming, which accepts the call.
            waits = [asyncio.create_task(session._accept_done.wait()),
                     asyncio.create_task(session.finished.wait())]
            done, pending = await asyncio.wait(waits, timeout=self.connect_timeout,
                                               return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if session._accepted:
                await session.run_sip(session._accepted, answered=True)
            elif not done:
                await self._resolve_silent_call(session)
            else:
                session.finished.set()
            return await self._finish(ctx, session)
        finally:
            self.sessions.pop(ctx.call_id, None)

    def on_sip_incoming(self, session_id, headers):
        """OpenAI announced a call handed over by the provider; True if it is ours to accept."""
        session = self.sessions.get(headers.get('X-Smitline-Call') or '')
        if not isinstance(session, SipPhoneSession) or not session.bridged:
            return False
        if not secrets.compare_digest(session.token, headers.get('X-Smitline-Token') or ''):
            return False
        if session.incoming.done():
            return True  # a retried webhook for a call already claimed
        return session.accept_incoming(session_id)

    async def _start_relay(self, ctx):
        openai = ctx.credentials('openai')
        twilio_creds = ctx.credentials('twilio')
        twilio = self.twilio_factory(twilio_creds)
        session = PhoneSession(
            self, ctx, api_key=openai['apiKey'], twilio=twilio,
            from_number=twilio_creds['fromNumber'],
            token=secrets.token_urlsafe(24), recording=self._recording(ctx),
            owner_phone=owner_settings(ctx, self.environ()).get('SMITLINE_OWNER_PHONE'))
        self.sessions[ctx.call_id] = session
        try:
            ctx.set_status('connecting')
            base = (await self._public_url()).rstrip('/')
            if session.canceled:
                return await self._finish(ctx, session)
            session.public_base = base
            stream_url = 'wss://' + base.split('://', 1)[1] + '/twilio/media'
            # SMITLINE_STREAM_REALTIME=1 lets SignalWire's player smooth packet delays and bursts.
            realtime = (getattr(twilio, 'flavor', 'twilio') == 'signalwire'
                        and self.environ().get('SMITLINE_STREAM_REALTIME') == '1')
            twiml = stream_twiml(stream_url, {'callId': ctx.call_id, 'token': session.token},
                                 realtime=realtime)
            created = await twilio.create_call(
                to=ctx.brief.to, from_=session.from_number, twiml=twiml,
                status_callback=f'{base}/twilio/status/{ctx.call_id}',
                amd_callback=f'{base}/twilio/amd/{ctx.call_id}',
                # A recorded call is recorded by Smitline itself (call_recorder.py): providers
                # stop at their answering-machine check and keep the audio behind their URLs.
                timeout=RING_SECONDS,
                time_limit=longest_call_seconds(ctx.brief) + 90)
            session.call_sid = created.get('sid')
            ctx.link(providerCallSid=session.call_sid, fromNumber=session.from_number)
            if session.canceled:
                await self._cancel_remote(session)
                return await self._finish(ctx, session)
            await self._await_call(ctx, session)
            return await self._finish(ctx, session)
        finally:
            self.sessions.pop(ctx.call_id, None)

    async def _await_call(self, ctx, session):
        """Wait for the call to end, but never forever."""
        waits = [asyncio.create_task(session.connected.wait()),
                 asyncio.create_task(session.finished.wait())]
        done, pending = await asyncio.wait(waits, timeout=self.connect_timeout,
                                           return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if not done:
            await self._resolve_silent_call(session)
            return
        limit = longest_call_seconds(ctx.brief) + OVERRUN_SECONDS
        try:
            await asyncio.wait_for(session.finished.wait(), limit)
        except asyncio.TimeoutError:
            session.fail('The call ran past its time limit and was ended.')
            await session.hangup('error')
            try:
                await asyncio.wait_for(session.finished.wait(), 15)
            except asyncio.TimeoutError:
                session.finished.set()

    async def _resolve_silent_call(self, session):
        """No audio stream and no final status in time: ask the phone provider (Twilio or
        SignalWire) what became of the call, then end it either way. The failure says what the
        provider answered, since that is what tells a bad number from a gateway nobody reaches."""
        status = None
        asked = None   # why the provider could not be asked, if it could not
        try:
            status = (await session.twilio.get_call(session.call_sid)).get('status')
        except Exception as error:
            asked = type(error).__name__
        if status in TWILIO_TERMINAL and status != 'failed':
            session.end_reason = session.end_reason or TWILIO_TERMINAL[status]
        elif status == 'in-progress':
            session.fail('The call was answered, but the phone provider could not reach the phone '
                         'gateway.')
            await self._hang_up_remote(session)
        elif status == 'failed':
            # The provider itself gave up on the call (an unreachable or invalid number, or a
            # carrier that turned it away) and never sent the final status to say so.
            session.fail('The phone provider could not place the call (status failed). Check the '
                         'number, then try again.')
        elif status:
            session.fail(f'The phone provider still had the call as {status} when it should have '
                         'connected, and sent no audio; the call was canceled.')
            await self._cancel_remote(session)
        else:
            session.fail('The phone provider sent no call status, and asking it failed: check that '
                         'the public address works.')
            await self._cancel_remote(session)
        ctx = getattr(session, 'ctx', None)
        ops_log.event(log, logging.WARNING, 'no call status from the phone provider',
                      callId=getattr(ctx, 'call_id', None), providerStatus=status, askFailed=asked,
                      connected=session.connected.is_set())
        if ctx is not None:
            ctx.event('call.provider_status', status=status or 'unknown')
        session.finished.set()

    async def _cancel_remote(self, session):
        if not session.call_sid:
            return
        try:
            await session.twilio.update_call(session.call_sid, status='canceled')
        except Exception:
            await self._hang_up_remote(session)

    async def _hang_up_remote(self, session):
        if not session.call_sid:
            return
        try:
            await session.twilio.update_call(session.call_sid, status='completed')
        except Exception:
            pass

    async def _finish(self, ctx, session):
        if session.tap is not None:
            session.tap.close()
        # The provider reports an outbound call's connected time in its status callback; an
        # incoming call gets no status callback, so it is not waited for.
        if session.phone_seconds is None and session.connected.is_set() and not session.inbound:
            try:
                await asyncio.wait_for(self._await_duration(session), self.status_grace)
            except asyncio.TimeoutError:
                pass
        if session.phone_seconds is None and session.connected.is_set():
            # No word from the provider: the connected time as measured here.
            session.phone_seconds = session.connected_seconds()
        reason = session.end_reason or ('canceled' if session.canceled else 'hangup')
        error = session.error_detail if reason == 'error' else None
        usage = self._usage(session)
        try:
            usage['phoneProvider'] = ctx.credentials('twilio').get('provider') or 'twilio'
        except Exception:
            pass
        await ctx.finish(reason, usage=usage, error=error)

    async def provider_price(self, credentials, record):
        """What Twilio or SignalWire charged for a finished call; None until it says."""
        sid = (record.get('line') or {}).get('providerCallSid')
        if not sid:
            return None
        body = await self.twilio_factory(credentials('twilio')).get_call(sid)
        return provider_price_from(body)

    async def start_inbound(self, ctx, *, call_sid, token):
        openai = ctx.credentials('openai')
        twilio_creds = ctx.credentials('twilio')
        session = PhoneSession(
            self, ctx, api_key=openai['apiKey'], twilio=self.twilio_factory(twilio_creds),
            from_number=twilio_creds.get('twilioNumber') or twilio_creds['fromNumber'],
            token=token, inbound=True,
            # Incoming calls are not recorded, so the greeting must not say they are.
            recording=False,
            owner_phone=owner_settings(ctx, self.environ()).get('SMITLINE_OWNER_PHONE'))
        session.call_sid = call_sid
        self.sessions[ctx.call_id] = session
        try:
            ctx.set_status('connecting')
            ctx.link(providerCallSid=call_sid)
            try:
                await asyncio.wait_for(session.connected.wait(), 30)
            except asyncio.TimeoutError:
                session.fail('The incoming call ended before its audio connected.')
                session.finished.set()
            if not session.finished.is_set():
                await self._await_call(ctx, session)
            await self._finish(ctx, session)
        finally:
            self.sessions.pop(ctx.call_id, None)

    async def _await_duration(self, session):
        while session.phone_seconds is None:
            await asyncio.sleep(0.2)

    @staticmethod
    def _usage(session):
        usage = {'voiceSeconds': int(session.voice_seconds())}
        if session.voice_model:
            usage['voiceModel'] = session.voice_model
        if session.phone_seconds is not None:
            usage['phoneSeconds'] = session.phone_seconds
        if session.holdbook.times:
            usage['holdSeconds'] = int(session.holdbook.seconds())
            # The part of it with the voice off: only the phone line costs anything then.
            usage['holdVoiceOffSeconds'] = int(session.holdbook.voice_off_seconds())
        usage.update(session.owner_usage())
        usage.update(session.judge_usage())
        usage.update(session.menu_usage())
        if any(session.backend_tokens.values()):
            usage['backendTokens'] = {key: value for key, value in session.backend_tokens.items()
                                      if value or key in ('input', 'output')}
            usage['backendModel'] = session.backend_model
        if session.backend_steps.steps:
            usage['backendSteps'] = list(session.backend_steps.steps)
        if session.connected.is_set():
            usage['audio'] = session.audio_stats()
        return usage

    # Twilio callbacks ----------------------------------------------------

    def on_status(self, call_id, params):
        session = self.sessions.get(call_id)
        if session is None:
            return False
        status = params.get('CallStatus')
        if params.get('CallDuration'):
            try:
                session.phone_seconds = int(params['CallDuration'])
            except ValueError:
                pass
        if status == 'ringing':
            session.ctx.set_status('ringing')
        elif status in TWILIO_TERMINAL:
            if session.phone_seconds is None:
                session.phone_seconds = 0
            if not session.connected.is_set():
                if status == 'failed':
                    code = params.get('ErrorCode') or params.get('SipResponseCode')
                    session.fail('Twilio could not place the call'
                                 + (f' (error {code}).' if code else '.'))
                else:
                    session.end_reason = session.end_reason or TWILIO_TERMINAL[status]
                session.finished.set()
        return True

    def on_amd(self, call_id, answered_by):
        session = self.sessions.get(call_id)
        if session is None:
            return False
        session.ctx.event('call.answered_by', answeredBy=answered_by or 'unknown')
        if (answered_by or '').startswith('machine') or answered_by == 'fax':
            session._spawn(session.machine_suspected(answered_by))
        return True

    # Line interface --------------------------------------------------------

    async def instruct(self, call_id, text, *, silent=False):
        session = self.sessions.get(call_id)
        return bool(session and await session.instruct(text, silent=silent))

    async def deliver(self, call_id, note):
        session = self.sessions.get(call_id)
        return bool(session and await session.deliver(note))

    def listen(self, call_id):
        """The call's audio tap; None for direct SIP, whose audio never passes through here."""
        session = self.sessions.get(call_id)
        tap = session.tap if session is not None else None
        return tap if tap is not None and not tap.closed else None

    async def end(self, call_id):
        session = self.sessions.get(call_id)
        if session is None:
            return False
        if session.connected.is_set():
            await session.wrap_up()
            return True
        # Not connected yet: start() checks this flag after each step, so a call
        # still being set up is never dialed, and one already dialed is canceled.
        session.canceled = True
        session.end_reason = session.end_reason or 'canceled'
        if isinstance(session, SipPhoneSession):
            await session._end_call()
            if not session.session_id:
                session.finished.set()
            return True
        await self._cancel_remote(session)
        session.finished.set()
        return True

    async def transfer(self, call_id):
        session = self.sessions.get(call_id)
        if session is None or not session.connected.is_set():
            raise NotReady('The call is not connected.')
        return await session.transfer()


def longest_call_seconds(brief):
    """The longest a phone call can last: its talk (maxMinutes), its time on hold
    (maxHoldMinutes) and the owner talking with them (phone_owner.OWNER_MAX_MINUTES)."""
    return (brief.max_minutes + brief.hold_minutes + OWNER_MAX_MINUTES) * 60


def owner_settings(ctx, fallback):
    """The call owner's settings; `fallback` (the installation's) for contexts without them."""
    settings = getattr(ctx, 'settings', None)
    return settings() if callable(settings) else fallback


def inbound_brief(environ, caller):
    """The brief for a call someone placed to us, from the called owner's settings.
    Withheld numbers are still answered."""
    context = None
    try:
        to = normalize_phone(caller or '')
    except ValueError:
        to = environ.get('TWILIO_FROM_NUMBER') or environ.get('SMITLINE_CALLER_ID') or '+10000000000'
        context = 'The caller withheld their number. Ask for a callback number.'
    notify = None
    try:
        if environ.get('SMITLINE_NOTIFY_WEBHOOK'):
            notify = {'webhookUrl': validate_webhook_url(environ['SMITLINE_NOTIFY_WEBHOOK'])}
    except ValueError as error:
        print(f'SMITLINE_NOTIFY_WEBHOOK is ignored: {error}', flush=True)
        notify = None
    payload = {
        'channel': 'phone',
        'to': to,
        'onBehalfOf': environ.get('SMITLINE_OWNER_NAME') or 'the owner',
        'objective': 'Answer an incoming call and take a clear message with a callback number.',
    }
    if context:
        payload['context'] = context
    if notify:
        payload['notify'] = notify
    return CallBrief.from_dict(payload)
