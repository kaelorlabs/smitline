"""Transmit GPT-Live speech without making conversational decisions locally."""
import asyncio
import array
import contextlib
import time

from adapters_base import UnmuteNotAllowed
from speech_gate import SpeechGate
from voice_activity import VoiceActivity

BYTES_PER_SECOND = 24000 * 2  # GPT-Live's meeting voice: 24 kHz, 16-bit, mono
# GPT-Live stops talking when someone talks over it but sends no event for it, and it makes
# speech faster than it plays, so the rest of what it was saying can still be waiting here. As on
# a phone call (phone_line.INTERRUPT_*): once someone in the meeting has talked this long while
# this much of the voice's speech is still to be heard, and the voice says nothing new for
# INTERRUPT_SETTLE seconds, it has stopped for them, and the rest is dropped.
INTERRUPT_MIN_SPEECH_MS = 500
INTERRUPT_MIN_QUEUED = 0.25
INTERRUPT_SETTLE = 0.35
# A microphone that does not open when the voice starts is tried again this often, this many times: a
# control that was not there yet, or a slow machine, must not leave Smitline silent for the meeting.
OPEN_AGAIN_SECONDS = 5.0
OPEN_TRIES = 12
# A mute someone in the meeting asked Smitline for (mute_self): what it is saying gets this long to
# be heard first, MUTE_SETTLE of it for a reply that is only starting; then the meeting gets
# MUTE_SHOWS seconds to show the microphone closed.
MUTE_SPEECH_TIMEOUT = 10.0
MUTE_SETTLE = 0.5
MUTE_SHOWS = 2.0
# Told that it is muted, the voice may say so, to nobody: what it starts to say within this many
# seconds of the mute is not an answer to anyone, whoever is talking in the meeting meanwhile.
MUTE_ACK_SECONDS = 5.0
HOST_MUTE_ERROR = 'The meeting microphone was muted. Smitline will not override it.'


def _waiting(queue):
    """What an asyncio.Queue holds, oldest first, without taking it out."""
    return tuple(getattr(queue, '_queue', ()))


def audible_pcm(data, threshold=160):
    """Return whether signed 16-bit PCM contains meaningful audio."""
    samples = array.array('h', data[:len(data) // 2 * 2])
    return any(abs(sample) > threshold for sample in samples)


class Participation:
    def __init__(self, adapter, microphone, state, quiet_seconds=.8, clock=time.monotonic,
                 on_presence=None, record=None):
        self.adapter, self.state = adapter, state
        self.gate = SpeechGate(microphone, clock=clock)
        # The talking picture (floorState) follows the voice as the meeting hears it: the
        # microphone's VoiceActivity, fed by each chunk it writes, or else what the gate writes.
        self.voice = getattr(microphone, 'voice', None)
        if self.voice is None:
            self.voice = VoiceActivity()
            self.gate.on_written = self.voice.feed
        self.voice.on_speaking.append(self._voice_changed)
        self.quiet_seconds = quiet_seconds
        self.clock = clock
        self.on_presence = on_presence
        self.record = record
        self.last_output_audio = float('-inf')
        # Queued as (audio, audible); audible_queued counts the pieces of speech among them.
        self.queue = asyncio.Queue(maxsize=500)
        self.audible_queued = 0
        self.lock = asyncio.Lock()
        self.platform_ready = False
        # Tries to open the microphone so far, and when the next one is due: None once it was open
        # (a mute after that is the host's, and stays) or when they are used up.
        self._open_tries, self._open_again_at = 0, None
        # Smitline closed the microphone itself because someone in the meeting asked (mute_self).
        # Only this mute is its own to undo; a host's or a participant's never is.
        self.self_muted = False
        self.mute_speech_timeout, self.mute_settle = MUTE_SPEECH_TIMEOUT, MUTE_SETTLE
        self.mute_shows, self.mute_ack_seconds = MUTE_SHOWS, MUTE_ACK_SECONDS
        self._switch = asyncio.Lock()  # one mute or unmute of its own at a time
        self._switching = False  # its own press is on its way: the page's change is not a host's
        self._spoken_to = False  # someone in the meeting has spoken since it muted itself
        self._ack_until = None  # until when the next thing the voice says is about the mute
        self._dropped_at = float('-inf')  # when speech was last dropped because it is muted
        self.interrupt_settle = INTERRUPT_SETTLE
        self._their_words = None  # [start_ms, end_ms] of what someone in the meeting says now
        self._interrupt_check = None
        self.state.update(
            muted=True,
            microphoneState='muted',
            floorState='listening',
            generated_audio_bytes=0,
            discarded_audio_bytes=0,
            audible_audio_bytes=0,
            interruptionsFollowed=0,
        )

    def offer(self, data):
        """Queue speech exactly when GPT-Live chooses to produce it."""
        self.state['generated_audio_bytes'] += len(data)
        audible = audible_pcm(data, threshold=80)
        now = self.clock()
        if audible:
            self.last_output_audio = now
            self.state['audible_audio_bytes'] += len(data)
        if not audible and self.queue.empty() and self.gate.muted:
            return
        try:
            self.queue.put_nowait((data, audible))
        except asyncio.QueueFull:
            self.state['discarded_audio_bytes'] += len(data)
            return
        if audible:
            self.audible_queued += 1

    def _discard_pending(self):
        while not self.queue.empty():
            data, audible = self.queue.get_nowait()
            self.state['discarded_audio_bytes'] += len(data)
            if audible:
                self.audible_queued = max(0, self.audible_queued - 1)

    def _arm_platform_microphone(self):
        self.platform_ready = True
        self._open_again_at = None
        self.self_muted = False
        self.state['microphoneState'] = 'open'
        if self.state.get('floorState') == 'platform_muted':
            self.state['floorState'] = 'listening'
        self.state.pop('error', None)
        self.state.pop('microphoneUnavailable', None)
        self.state.pop('microphoneMutedBy', None)

    def _event(self, kind, **details):
        if self.record is not None:
            self.record.event(kind, **details)

    async def _open_platform_microphone(self):
        """Open the meeting's microphone. Returns None once it is open, else what went wrong."""
        try:
            await self.adapter.unmute()
            if await self.adapter.get_microphone_state() != 'open':
                raise RuntimeError('Microphone opening could not be confirmed')
            self._arm_platform_microphone()
            if self._open_tries and self.record is not None:
                self.record.event('microphone_opened', tries=self._open_tries + 1)
            return None
        except Exception as error:
            self.platform_ready = False
            self._open_tries += 1
            again = self._open_tries < OPEN_TRIES and not isinstance(error, UnmuteNotAllowed)
            self._open_again_at = self.clock() + OPEN_AGAIN_SECONDS if again else None
            if self._open_tries == 1:
                reason = (str(error).splitlines() or [''])[0][:200] or type(error).__name__
                print(f'The meeting microphone did not open: {reason}', flush=True)
                if self.record is not None:
                    self.record.event('microphone_unavailable', reason=reason)
            # microphoneState soon says what the page shows again (muted); this stays until it opens.
            self.state.update(microphoneState='blocked', floorState='platform_muted',
                              microphoneUnavailable=True)
            self.state['error'] = 'Microphone unavailable. Check the meeting microphone permissions.'
            if self.on_presence:
                self.on_presence()
            return error

    def _closed_by_the_meeting(self, actual):
        """The microphone was open and the meeting no longer shows it so, and Smitline did not close
        it: a host or a participant did. It stays closed."""
        self.platform_ready = False
        self.state.update(muted=True, microphoneState=actual, floorState='platform_muted')
        self.state['error'] = HOST_MUTE_ERROR
        if actual in ('muted', 'blocked'):
            self.state['microphoneMutedBy'] = 'host'
            self._event('microphone_muted', by='host')
        if self.on_presence:
            self.on_presence()

    async def platform_microphone_changed(self, actual):
        """Respect a host mute. Resume playback only after the operator unmutes. A microphone that
        never opened was not muted by anyone: it is tried again. One that Smitline muted itself
        (mute_self) is no host mute: it stays as it is until Smitline opens it again, the host asks
        it to unmute, or the meeting shows it open."""
        if self._switching:
            return False  # its own press is on its way; mute_self or unmute_self reads the outcome
        if actual == 'open':
            if self.platform_ready:
                return False
            own = self.self_muted
            self._arm_platform_microphone()
            if own:
                self._event('microphone_unmuted', by='meeting')
            if self.on_presence:
                self.on_presence()
            return True
        if not self.platform_ready:
            if await self.accept_host_unmute(actual):
                return True
            if self._open_again_at is None or self.clock() < self._open_again_at:
                return False
            await self._open_platform_microphone()
            if self.platform_ready and self.on_presence:
                self.on_presence()
            return self.platform_ready
        self.platform_ready = False
        async with self.lock:
            self._discard_pending()
            await self.gate.set_muted(True)
        self._closed_by_the_meeting(actual)
        return True

    async def _shows(self, *states, seconds):
        """The meeting shows the microphone in one of these states within `seconds`."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            with contextlib.suppress(Exception):
                if await self.adapter.get_microphone_state() in states:
                    return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(.1)

    def _not_its_own(self):
        """Why a closed microphone is not Smitline's to change: the host's, or it never opened."""
        return 'unavailable' if self.state.get('microphoneUnavailable') else 'muted_by_host'

    async def mute_self(self, *, told=True):
        """Mute the meeting's microphone because someone in the meeting asked Smitline to.

        What it is saying is heard first. Returns 'muted' once the meeting shows the microphone
        closed; 'already_muted' when Smitline had muted it before; 'muted_by_host' or 'unavailable'
        when it is closed and not by Smitline (nothing changes, and that mute stays the host's);
        'failed' when the meeting still shows it open. `told`: the voice is told the outcome (a
        tool result), so what it says next is about the mute."""
        async with self._switch:
            if self.self_muted:
                self._muted_from_now(told)
                return 'already_muted'
            await self.finish_speaking(self.mute_speech_timeout, settle=self.mute_settle)
            async with self.lock:
                if not self.platform_ready:  # a host's mute, perhaps of a moment ago, or never open
                    return self._not_its_own()
                self._switching = True
                try:
                    with contextlib.suppress(Exception):
                        await self.adapter.mute()
                    closed = await self._shows('muted', 'blocked', seconds=self.mute_shows)
                finally:
                    self._switching = False
                if not closed:
                    self._event('microphone_mute_failed')
                    return 'failed'
                self.platform_ready = False
                self.self_muted = True
                self._muted_from_now(told)
                self._discard_pending()
                await self.gate.set_muted(True)
                self.state.update(muted=True, microphoneState='muted', microphoneMutedBy='self',
                                  floorState='platform_muted')
                self.state.pop('error', None)
            self._event('microphone_muted', by='self')
            if self.on_presence:
                self.on_presence()
            return 'muted'

    def _muted_from_now(self, told):
        """The mute starts (again) now: nobody has spoken since, and what a voice that is told of
        it says next is about the mute."""
        self._spoken_to = False
        self._ack_until = self.clock() + self.mute_ack_seconds if told else None
        self._dropped_at = float('-inf')

    async def unmute_self(self):
        """Open the microphone again because someone in the meeting asked Smitline to. Only a mute
        of its own is undone: 'open' once the meeting shows it open, 'already_open', 'muted_by_host'
        or 'unavailable' when the mute is not Smitline's (nothing is pressed), 'not_allowed' when
        the host lets nobody unmute, and 'failed'."""
        async with self._switch:
            async with self.lock:
                return await self._unmute_self('asked')

    async def _unmute_self(self, why):
        """With the lock held. `why`: 'asked', or 'spoken_to' when it opens to answer someone."""
        if self.platform_ready:
            return 'already_open'
        if not self.self_muted:
            return self._not_its_own()
        self._open_tries = 0
        self._switching = True
        try:
            error = await self._open_platform_microphone()
        finally:
            self._switching = False
        if error is None:
            self._event('microphone_unmuted', by='self', why=why)
            if self.on_presence:
                self.on_presence()
            return 'open'
        # It asked for an open microphone and did not get one: from here on this is the microphone
        # that does not open (tried again, or waiting for the host to ask), not a mute of its own.
        self.self_muted = False
        self.state.pop('microphoneMutedBy', None)
        return 'not_allowed' if isinstance(error, UnmuteNotAllowed) else 'failed'

    async def _opens_to_answer(self, audible):
        """With the lock held, for a piece of the voice's audio while Smitline has muted itself: True
        once the microphone is open for it. Like a person who unmutes to answer, it opens when the
        voice speaks after someone in the meeting has; the piece waits here meanwhile, and what
        follows it waits in the queue, so nothing of the answer is lost. What the voice says before
        anyone has spoken, and what it says about the mute right after it, is dropped, to its end."""
        if not audible:
            return False
        now = self.clock()
        about_the_mute = self._ack_until is not None and now <= self._ack_until
        if not self._spoken_to or about_the_mute or now - self._dropped_at <= self.quiet_seconds:
            self._ack_until = None  # one thing said about the mute, and it ends with a pause
            self._dropped_at = now
            return False
        await self._unmute_self('spoken_to')
        return self.platform_ready

    async def accept_host_unmute(self, actual):
        """Unmute only when the host explicitly asks, e.g. Zoom's "Ask to unmute" dialog."""
        accept = getattr(self.adapter, 'accept_unmute_request', None)
        if actual not in ('muted', 'blocked') or accept is None:
            return False
        try:
            if not await accept():
                return False
            for _ in range(20):
                if await self.adapter.get_microphone_state() == 'open':
                    break
                await asyncio.sleep(.1)
            else:
                return False
        except Exception:
            return False
        self._arm_platform_microphone()
        if self.record is not None:
            self.record.event('host_unmute_accepted')
        if self.on_presence:
            self.on_presence()
        return True

    def _voice_changed(self, speaking):
        """floorState is speaking from the first audible chunk written to the meeting until
        voice_activity.RELEASE_SECONDS after the last, whatever GPT-Live has delivered: it
        delivers faster than real time and streams silence between replies."""
        floor = self.state.get('floorState')
        if speaking and floor != 'speaking':
            self.state['floorState'] = 'speaking'
        elif not speaking and floor == 'speaking':
            self.state['floorState'] = 'listening'
        else:
            return
        if self.on_presence:
            self.on_presence()

    def speaking(self):
        """Speech is still waiting, being written, or was produced or written within quiet_seconds.

        Only audible audio counts. GPT-Live streams silence between replies, which keeps the
        queues and the paced writer busy; counting that as speech meant a meeting agent that
        said goodbye never left (the 2026-11-05 Zoom trial).
        """
        gate = self.gate
        last_speech = max(self.last_output_audio, gate.last_audible_written)
        return (self.audible_queued > 0 or gate.audible_queued > 0 or gate.writing_audible
                or self.clock() - last_speech <= self.quiet_seconds)

    async def finish_speaking(self, timeout, settle=1.0):
        """Wait for what the voice is saying (a goodbye) to be heard, at most `timeout` seconds.
        `settle` gives a reply that is still being generated time to start arriving."""
        await asyncio.sleep(settle)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0, timeout - settle)
        while self.speaking() and loop.time() < deadline:
            await asyncio.sleep(.05)

    async def stop_output(self, mute_platform=False):
        async with self.lock:
            self._discard_pending()
            await self.gate.set_muted(True)
            self.state['muted'] = True
            if mute_platform:
                # Once the agent has left the meeting there is no microphone there to mute
                # (adapters_base.leave_meeting); trying took Zoom three seconds.
                if not getattr(self.adapter, 'left_meeting', False):
                    with contextlib.suppress(Exception):
                        await self.adapter.mute()
                self.platform_ready = False
                self.state['microphoneState'] = 'muted'

    def unsaid_seconds(self):
        """How much of the voice's speech is still to be heard: what waits at the gate, then
        here, up to its last audible piece (silence after that does not count)."""
        waiting = [(data, audible) for _generation, data, audible in _waiting(self.gate.queue)]
        waiting += _waiting(self.queue)
        total = unsaid = 0
        for data, audible in waiting:
            total += len(data)
            if audible:
                unsaid = total
        return unsaid / BYTES_PER_SECOND

    def heard(self, start_ms=None, end_ms=None):
        """Someone in the meeting is talking: a piece of GPT-Live's input transcript, with its
        times. Once they have talked for INTERRUPT_MIN_SPEECH_MS while the voice still has
        INTERRUPT_MIN_QUEUED seconds to say, it is checked INTERRUPT_SETTLE seconds later; if it
        has said nothing new, it stopped for them, and the rest is dropped (drop_unsaid). A short
        "mhm" does not stop it, and neither does talk it carries on over."""
        if self.self_muted:
            self._spoken_to = True
        words = self._their_words
        if words is None:
            words = self._their_words = [start_ms, end_ms]
        elif end_ms is not None:
            words[1] = end_ms
        if self._interrupt_check is not None and not self._interrupt_check.done():
            return
        if self.unsaid_seconds() < INTERRUPT_MIN_QUEUED:
            return
        if None not in words and words[1] - words[0] < INTERRUPT_MIN_SPEECH_MS:
            return
        self._interrupt_check = asyncio.create_task(
            self._follow_interruption(self.clock()), name='meeting_interruption')

    def said(self):
        """A piece of the voice's own transcript: what the meeting says next starts anew."""
        self._their_words = None

    async def _follow_interruption(self, spoke_at):
        await asyncio.sleep(self.interrupt_settle)
        if self.last_output_audio > spoke_at:
            return  # it carried on talking: GPT-Live chose to
        if self.unsaid_seconds() < INTERRUPT_MIN_QUEUED:
            return
        unsaid = await self.drop_unsaid()
        self.state['interruptionsFollowed'] = self.state.get('interruptionsFollowed', 0) + 1
        if self.record is not None:
            self.record.event('interrupted', unsaid_ms=int(unsaid * 1000))

    async def drop_unsaid(self):
        """Someone talked over the voice and it stopped: drop what it has not said yet, here, at
        the gate and in the microphone's buffer. Its next reply opens the gate again. Returns the
        seconds of speech dropped."""
        async with self.lock:
            unsaid = self.unsaid_seconds()
            self._discard_pending()
            await self.gate.set_muted(True)
            self.state['muted'] = True
            if self.state.get('floorState') == 'speaking':
                self.state['floorState'] = 'listening'
        if self.on_presence:
            self.on_presence()
        return unsaid

    async def run(self):
        writer = asyncio.create_task(self.gate.run())
        await self._open_platform_microphone()
        try:
            while True:
                try:
                    data, audible = await asyncio.wait_for(self.queue.get(), .05)
                except TimeoutError:
                    if (self.clock() - self.last_output_audio > self.quiet_seconds and
                            self.gate.queue.empty() and not self.gate.writing and not self.gate.muted):
                        async with self.lock:
                            await self.gate.drain()
                            self.state['output_bytes'] = self.gate.output_bytes
                            await asyncio.sleep(.04)
                            if (self.queue.empty() and
                                    self.clock() - self.last_output_audio > self.quiet_seconds):
                                await self.gate.set_muted(True)
                                self.state.update(muted=True, floorState='listening')
                                if self.on_presence:
                                    self.on_presence()
                    continue
                try:
                    async with self.lock:
                        if self.self_muted and not await self._opens_to_answer(audible):
                            self.state['discarded_audio_bytes'] += len(data)
                            continue
                        actual = await self.adapter.get_microphone_state()
                        if actual == 'open' and not self.platform_ready:
                            self._arm_platform_microphone()
                        if not self.platform_ready:
                            self.state['discarded_audio_bytes'] += len(data)
                            continue
                        if actual != 'open':
                            self.state['discarded_audio_bytes'] += len(data)
                            self._closed_by_the_meeting(actual)
                            continue
                        if self.gate.muted:
                            await self.gate.set_muted(False)
                            self.state['muted'] = False
                        # The gate counts this piece of speech from here on.
                        self.gate.offer(data, audible=audible)
                finally:
                    if audible:
                        self.audible_queued = max(0, self.audible_queued - 1)
                self.state['output_bytes'] = self.gate.output_bytes
        finally:
            if self._interrupt_check is not None:
                self._interrupt_check.cancel()
            await self.stop_output(mute_platform=True)
            self.state['output_bytes'] = self.gate.output_bytes
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
