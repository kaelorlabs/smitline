"""Smitline mutes and unmutes its own microphone when someone in the meeting asks (set_microphone):
Participation.mute_self and unmute_self, the backend tool in bridge.run_voice, the mute check, and
the same on a page for each platform."""
import asyncio
import base64
import copy
import json
import struct
import unittest
from unittest.mock import patch

from adapters_base import UnmuteNotAllowed
import meeting_microphone
from meeting_microphone import (MUTE_RESULTS, UNMUTE_RESULTS, MuteJudge, last_exchange,
                                microphone_result)
from participation import HOST_MUTE_ERROR, Participation
from test_adapters import BrowserCase
from test_participation import (Adapter, FakeLiveSocket, HostAskingAdapter, IdleSpeaker, Mic,
                                PacedMic, RecordingArchive, pcm, until)


class Meeting(Adapter):
    """A meeting whose microphone button takes `press` seconds; it counts every press."""

    def __init__(self, press=0.0):
        super().__init__()
        self.press = press
        self.mutes = 0
        self.unmutes = 0
        self.refuse = None  # what an unmute raises
        self.stuck_open = False  # a mute that does nothing

    async def mute(self):
        self.mutes += 1
        await asyncio.sleep(self.press)
        if not self.stuck_open:
            self.state = 'muted'

    async def unmute(self):
        self.unmutes += 1
        await asyncio.sleep(self.press)
        if self.refuse is not None:
            raise self.refuse
        await super().unmute()


class HeardMic(Mic):
    """Notes what the meeting showed for the microphone as each piece of speech was written."""

    def __init__(self, adapter):
        super().__init__()
        self.adapter = adapter
        self.shown = []

    async def write(self, data):
        self.shown.append(self.adapter.state)
        await super().write(data)


def speech(number, ms=20):
    """A piece of speech that can be told from the others."""
    return pcm(500 + number, ms)


class SelfMuteCase(unittest.IsolatedAsyncioTestCase):
    async def start(self, adapter=None, microphone=None, **settings):
        self.adapter = adapter or Meeting()
        self.microphone = microphone or HeardMic(self.adapter)
        self.state, self.record = {}, RecordingArchive()
        self.participation = Participation(self.adapter, self.microphone, self.state,
                                           quiet_seconds=.05, record=self.record)
        self.participation.mute_settle = 0
        self.participation.mute_shows = .3
        for name, value in settings.items():
            setattr(self.participation, name, value)
        task = asyncio.create_task(self.participation.run())
        self.addAsyncCleanup(self._stop, task)
        await until(lambda: self.participation.platform_ready or self.state.get('microphoneUnavailable'))
        return self.participation

    @staticmethod
    async def _stop(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def events(self, kind):
        return [details for name, details in self.record.events if name == kind]

    async def settle(self, seconds=.15):
        await asyncio.sleep(seconds)


class MutingItselfTests(SelfMuteCase):
    async def test_asked_to_mute_it_mutes_and_says_it_was_its_own_doing(self):
        participation = await self.start()
        self.assertEqual(await participation.mute_self(), 'muted')
        self.assertEqual((self.adapter.state, self.adapter.mutes), ('muted', 1))
        self.assertTrue(participation.self_muted)
        self.assertFalse(participation.platform_ready)
        self.assertTrue(participation.gate.muted)
        self.assertEqual(self.state['microphoneState'], 'muted')
        self.assertEqual(self.state['microphoneMutedBy'], 'self')
        self.assertEqual(self.state['floorState'], 'platform_muted')
        self.assertTrue(self.state['muted'])
        self.assertNotIn('error', self.state)  # not the host's mute, and nothing went wrong
        self.assertEqual(self.events('microphone_muted'), [{'by': 'self'}])

    async def test_what_it_is_saying_is_heard_before_the_microphone_closes(self):
        adapter = Meeting()
        participation = await self.start(adapter, PacedMic())
        pieces = [speech(number, 100) for number in range(4)]
        for piece in pieces:
            participation.offer(piece)
        self.assertEqual(await participation.mute_self(), 'muted')
        self.assertEqual(self.microphone.data, pieces)
        self.assertEqual(adapter.state, 'muted')

    async def test_speech_that_never_ends_does_not_keep_the_microphone_open(self):
        participation = await self.start(Meeting(), PacedMic(), mute_speech_timeout=.3)

        async def talk():
            while True:
                participation.offer(speech(1, 50))
                await asyncio.sleep(.04)
        talking = asyncio.create_task(talk())
        try:
            self.assertEqual(await asyncio.wait_for(participation.mute_self(), 2), 'muted')
        finally:
            talking.cancel()
        self.assertEqual(self.adapter.state, 'muted')

    async def test_what_was_waiting_is_dropped_once_it_is_muted(self):
        participation = await self.start(Meeting(), PacedMic(), mute_speech_timeout=0)
        for number in range(6):
            participation.offer(speech(number, 100))
        await asyncio.sleep(.05)
        self.assertEqual(await participation.mute_self(), 'muted')
        written = len(self.microphone.data)
        self.assertLess(written, 6)
        await self.settle(.4)
        self.assertEqual(len(self.microphone.data), written)
        self.assertTrue(participation.queue.empty())
        self.assertEqual(participation.unsaid_seconds(), 0)

    async def test_a_host_mute_is_not_taken_over(self):
        participation = await self.start()
        self.adapter.state = 'muted'
        await participation.platform_microphone_changed('muted')
        self.assertEqual(self.state['microphoneMutedBy'], 'host')
        self.assertEqual(await participation.mute_self(), 'muted_by_host')
        self.assertEqual(self.adapter.mutes, 0)
        self.assertFalse(participation.self_muted)
        self.assertEqual(self.state['microphoneMutedBy'], 'host')
        self.assertEqual(self.state['error'], HOST_MUTE_ERROR)
        self.assertEqual(self.events('microphone_muted'), [{'by': 'host'}])

    async def test_a_microphone_that_never_opened_is_not_its_own_mute(self):
        adapter = Meeting()
        adapter.refuse = RuntimeError('no microphone control')
        participation = await self.start(adapter)
        self.assertEqual(await participation.mute_self(), 'unavailable')
        self.assertEqual(await participation.unmute_self(), 'unavailable')
        self.assertEqual((adapter.mutes, adapter.unmutes), (0, 1))  # the one try at the start
        self.assertFalse(participation.self_muted)

    async def test_asked_again_it_is_already_muted(self):
        participation = await self.start()
        await participation.mute_self()
        self.assertEqual(await participation.mute_self(), 'already_muted')
        self.assertEqual(self.adapter.mutes, 1)
        self.assertEqual(self.events('microphone_muted'), [{'by': 'self'}])

    async def test_a_mute_the_meeting_does_not_show_is_not_counted(self):
        adapter = Meeting()
        adapter.stuck_open = True
        participation = await self.start(adapter)
        self.assertEqual(await participation.mute_self(), 'failed')
        self.assertFalse(participation.self_muted)
        self.assertTrue(participation.platform_ready)
        self.assertEqual(self.state['microphoneState'], 'open')
        self.assertNotIn('microphoneMutedBy', self.state)
        self.assertEqual(self.events('microphone_muted'), [])
        piece = speech(1)
        participation.offer(piece)
        await until(lambda: self.microphone.data == [piece])  # it still speaks

    async def test_a_host_who_mutes_first_keeps_the_mute(self):
        # While its last words play, the host mutes it: that mute is the host's, not its own.
        participation = await self.start(Meeting(), PacedMic(), mute_settle=.2)
        muting = asyncio.create_task(participation.mute_self())
        await asyncio.sleep(.05)
        self.adapter.state = 'muted'
        await participation.platform_microphone_changed('muted')
        self.assertEqual(await muting, 'muted_by_host')
        self.assertFalse(participation.self_muted)
        self.assertEqual(self.adapter.mutes, 0)
        self.assertEqual(self.state['microphoneMutedBy'], 'host')


class UnmutingItselfTests(SelfMuteCase):
    async def test_asked_to_unmute_it_opens_its_own_mute_and_speaks_again(self):
        participation = await self.start()
        await participation.mute_self()
        self.assertEqual(await participation.unmute_self(), 'open')
        self.assertEqual((self.adapter.state, self.adapter.unmutes), ('open', 2))
        self.assertFalse(participation.self_muted)
        self.assertTrue(participation.platform_ready)
        self.assertEqual(self.state['microphoneState'], 'open')
        self.assertEqual(self.state['floorState'], 'listening')
        self.assertNotIn('microphoneMutedBy', self.state)
        self.assertNotIn('error', self.state)
        self.assertEqual(self.events('microphone_unmuted'), [{'by': 'self', 'why': 'asked'}])
        piece = speech(1)
        participation.offer(piece)
        await until(lambda: self.microphone.data == [piece])

    async def test_a_host_mute_is_never_undone(self):
        participation = await self.start()
        self.adapter.state = 'muted'
        await participation.platform_microphone_changed('muted')
        self.assertEqual(await participation.unmute_self(), 'muted_by_host')
        self.assertEqual((self.adapter.state, self.adapter.unmutes), ('muted', 1))
        self.assertFalse(participation.platform_ready)
        self.assertEqual(self.state['error'], HOST_MUTE_ERROR)
        self.assertEqual(self.events('microphone_unmuted'), [])
        # Spoken to, it does not open it either.
        participation.heard(0, 900)
        participation.offer(speech(1))
        await self.settle()
        self.assertEqual((self.adapter.state, self.adapter.unmutes), ('muted', 1))
        self.assertEqual(self.microphone.data, [])

    async def test_an_open_microphone_is_left_open(self):
        participation = await self.start()
        self.assertEqual(await participation.unmute_self(), 'already_open')
        self.assertEqual(self.adapter.unmutes, 1)

    async def test_a_host_who_lets_nobody_unmute_is_respected(self):
        participation = await self.start()
        await participation.mute_self()
        self.adapter.refuse = UnmuteNotAllowed('The host does not let participants unmute themselves')
        self.assertEqual(await participation.unmute_self(), 'not_allowed')
        self.assertEqual(self.adapter.state, 'muted')
        self.assertFalse(participation.self_muted)  # from here on it waits for the host to ask
        self.assertFalse(participation.platform_ready)
        self.assertEqual(self.state['microphoneState'], 'blocked')
        self.assertTrue(self.state['microphoneUnavailable'])
        self.assertNotIn('microphoneMutedBy', self.state)
        self.assertIsNone(participation._open_again_at)  # and is not pressed again
        self.assertFalse(await participation.platform_microphone_changed('muted'))
        self.assertEqual(self.adapter.unmutes, 2)
        self.assertEqual(await participation.unmute_self(), 'unavailable')
        self.assertEqual(self.adapter.unmutes, 2)

    async def test_the_host_can_still_ask_it_to_unmute_after_that(self):
        adapter = HostAskingAdapter()
        adapter.block = False
        participation = await self.start(adapter)
        await participation.mute_self()
        adapter.block = True
        with patch.object(Adapter, 'unmute', side_effect=UnmuteNotAllowed('host')):
            self.assertEqual(await participation.unmute_self(), 'not_allowed')
        adapter.host_asked = True
        self.assertTrue(await participation.platform_microphone_changed('muted'))
        self.assertTrue(participation.platform_ready)
        self.assertEqual(adapter.accepted, 1)

    async def test_an_unmute_that_fails_is_tried_again_like_one_at_the_start(self):
        now = [100.0]
        self.adapter = Meeting()
        self.microphone, self.state, self.record = HeardMic(self.adapter), {}, RecordingArchive()
        participation = self.participation = Participation(
            self.adapter, self.microphone, self.state, record=self.record, clock=lambda: now[0])
        participation.mute_settle, participation.mute_speech_timeout = 0, 0
        self.adapter.refuse = RuntimeError('slow to start')  # the first try of the meeting failed too
        await participation._open_platform_microphone()
        self.adapter.refuse = None
        await participation._open_platform_microphone()
        await participation.mute_self()
        self.adapter.refuse = RuntimeError('the control was not there')
        self.assertEqual(await participation.unmute_self(), 'failed')
        self.assertFalse(participation.self_muted)
        self.assertTrue(self.state['microphoneUnavailable'])
        # Said again, and tried again as often as at the start: the tries start anew.
        self.assertEqual(self.events('microphone_unavailable'),
                         [{'reason': 'slow to start'}, {'reason': 'the control was not there'}])
        self.assertEqual(participation._open_tries, 1)
        self.adapter.refuse = None
        self.assertFalse(await participation.platform_microphone_changed('muted'))  # not yet
        now[0] += 5.1
        self.assertTrue(await participation.platform_microphone_changed('muted'))
        self.assertEqual(self.adapter.state, 'open')
        self.assertTrue(participation.platform_ready)


class AnsweringWhileMutedTests(SelfMuteCase):
    async def test_what_it_says_before_anyone_has_spoken_is_dropped(self):
        # Told that it is muted, the voice may say so: nobody hears that, and it opens nothing.
        participation = await self.start(mute_ack_seconds=0)
        await participation.mute_self()
        for number in range(3):
            participation.offer(speech(number))
        await self.settle()
        self.assertEqual(self.microphone.data, [])
        self.assertEqual((self.adapter.state, self.adapter.unmutes), ('muted', 1))
        self.assertTrue(participation.self_muted)
        self.assertEqual(self.state['discarded_audio_bytes'], 3 * len(speech(0)))

    async def test_spoken_to_it_unmutes_first_and_loses_none_of_its_answer(self):
        adapter = Meeting()
        participation = await self.start(adapter, mute_ack_seconds=0)
        await participation.mute_self()
        adapter.press = .3  # the unmute takes a moment, and the answer keeps coming meanwhile
        participation.heard(0, 900)
        pieces = [speech(number) for number in range(6)]
        for piece in pieces:
            participation.offer(piece)
            await asyncio.sleep(.02)
        self.assertEqual(self.microphone.data, [])  # nothing goes out while the press is on its way
        await until(lambda: len(self.microphone.data) == len(pieces))
        self.assertEqual(self.microphone.data, pieces)
        self.assertEqual(set(self.microphone.shown), {'open'})
        self.assertEqual(adapter.unmutes, 2)
        self.assertFalse(participation.self_muted)
        self.assertEqual(self.state['microphoneState'], 'open')
        self.assertNotIn('microphoneMutedBy', self.state)
        self.assertEqual(self.events('microphone_unmuted'), [{'by': 'self', 'why': 'spoken_to'}])

    async def test_silence_from_the_voice_opens_nothing(self):
        participation = await self.start(mute_ack_seconds=0)
        await participation.mute_self()
        participation.heard(0, 900)
        participation.queue.put_nowait((pcm(0, 20), False))
        await self.settle()
        self.assertEqual((self.adapter.state, self.adapter.unmutes), ('muted', 1))

    async def test_words_from_before_the_mute_do_not_count_as_spoken_to(self):
        participation = await self.start(mute_ack_seconds=0)
        participation.heard(0, 900)  # the request to mute itself
        await participation.mute_self()
        participation.offer(speech(1))
        await self.settle()
        self.assertEqual(self.adapter.state, 'muted')
        self.assertEqual(self.microphone.data, [])

    async def test_what_it_says_about_the_mute_is_dropped_whoever_is_talking(self):
        # People carry on talking after asking it to mute; its "I'm muted" is still not an answer.
        participation = await self.start(mute_ack_seconds=5, quiet_seconds=.2)
        await participation.mute_self()
        participation.heard(0, 900)
        for number in range(3):
            participation.offer(speech(number))
            await asyncio.sleep(.01)
        await self.settle(.4)
        self.assertEqual(self.microphone.data, [])
        self.assertEqual(self.adapter.state, 'muted')
        # That was the one thing it says about the mute: its next words are an answer.
        answer = speech(9)
        participation.offer(answer)
        await until(lambda: self.microphone.data == [answer])
        self.assertEqual(self.adapter.state, 'open')

    async def test_a_mute_it_is_not_told_about_has_nothing_said_about_it(self):
        # Muted by the mute check, the voice gets no tool result, so what it says is an answer.
        participation = await self.start(mute_ack_seconds=5)
        self.assertEqual(await participation.mute_self(told=False), 'muted')
        participation.heard(0, 900)
        answer = speech(1)
        participation.offer(answer)
        await until(lambda: self.microphone.data == [answer])

    async def test_speech_being_dropped_is_dropped_to_its_end(self):
        # Someone speaks while it says "I'm muted" to nobody: the rest of that is not an answer.
        participation = await self.start(mute_ack_seconds=0, quiet_seconds=.2)
        await participation.mute_self()
        participation.offer(speech(1))
        await asyncio.sleep(.02)
        participation.heard(0, 900)
        participation.offer(speech(2))
        await asyncio.sleep(.02)
        participation.offer(speech(3))
        await self.settle(.4)
        self.assertEqual(self.microphone.data, [])
        self.assertEqual(self.adapter.state, 'muted')
        answer = speech(4)  # after a pause it is an answer
        participation.offer(answer)
        await until(lambda: self.microphone.data == [answer])

    async def test_asked_to_mute_again_starts_the_mute_anew(self):
        participation = await self.start(mute_ack_seconds=0)
        await participation.mute_self()
        participation.heard(0, 900)
        self.assertEqual(await participation.mute_self(), 'already_muted')
        participation.offer(speech(1))
        await self.settle()
        self.assertEqual(self.adapter.state, 'muted')
        self.assertEqual(self.microphone.data, [])

    async def test_an_answer_it_cannot_unmute_for_is_not_played(self):
        participation = await self.start(mute_ack_seconds=0)
        await participation.mute_self()
        self.adapter.refuse = UnmuteNotAllowed('host')
        participation.heard(0, 900)
        participation.offer(speech(1))
        await until(lambda: self.state.get('microphoneUnavailable'))
        await self.settle()
        self.assertEqual(self.microphone.data, [])
        self.assertEqual(self.state['microphoneState'], 'blocked')
        self.assertFalse(participation.self_muted)


class WatchingTheMeetingTests(SelfMuteCase):
    """bridge.watch_microphone reads the meeting's microphone five times a second and tells
    Participation (platform_microphone_changed)."""

    async def test_its_own_mute_is_not_taken_for_a_hosts(self):
        participation = await self.start()
        await participation.mute_self()
        for _ in range(3):
            self.assertFalse(await participation.platform_microphone_changed('muted'))
        self.assertTrue(participation.self_muted)
        self.assertEqual(self.state['microphoneMutedBy'], 'self')
        self.assertNotIn('error', self.state)
        self.assertEqual(self.adapter.unmutes, 1)  # and it is not "tried again" either
        self.assertEqual(self.events('microphone_muted'), [{'by': 'self'}])

    async def test_the_meeting_is_not_read_as_a_host_mute_while_its_own_press_is_on_its_way(self):
        adapter = Meeting()
        participation = await self.start(adapter)

        async def mute():  # the page shows it muted a moment before the press returns
            adapter.mutes += 1
            adapter.state = 'muted'
            await asyncio.sleep(.2)
        adapter.mute = mute
        muting = asyncio.create_task(participation.mute_self())
        await until(lambda: adapter.state == 'muted')
        self.assertFalse(await participation.platform_microphone_changed('muted'))
        self.assertEqual(await muting, 'muted')
        self.assertEqual(self.state['microphoneMutedBy'], 'self')
        self.assertNotIn('error', self.state)
        self.assertEqual(self.events('microphone_muted'), [{'by': 'self'}])

    async def test_its_own_unmute_on_its_way_is_not_the_meetings(self):
        adapter = Meeting()
        participation = await self.start(adapter)
        await participation.mute_self()

        async def unmute():  # the page shows it open a moment before the press returns
            adapter.unmutes += 1
            adapter.state = 'open'
            await asyncio.sleep(.2)
        adapter.unmute = unmute
        opening = asyncio.create_task(participation.unmute_self())
        await until(lambda: adapter.state == 'open')
        self.assertFalse(await participation.platform_microphone_changed('open'))
        self.assertEqual(await opening, 'open')
        self.assertEqual(self.events('microphone_unmuted'), [{'by': 'self', 'why': 'asked'}])

    async def test_a_hosts_request_to_unmute_is_accepted_while_it_has_muted_itself(self):
        adapter = HostAskingAdapter()
        adapter.block = False
        participation = await self.start(adapter)
        await participation.mute_self()
        self.assertFalse(await participation.platform_microphone_changed('muted'))
        adapter.host_asked = True
        self.assertTrue(await participation.platform_microphone_changed('muted'))
        self.assertEqual(adapter.accepted, 1)
        self.assertFalse(participation.self_muted)
        self.assertTrue(participation.platform_ready)
        self.assertEqual(self.state['microphoneState'], 'open')
        self.assertNotIn('microphoneMutedBy', self.state)
        self.assertIn(('host_unmute_accepted', {}), self.record.events)

    async def test_a_microphone_the_meeting_shows_open_again_is_no_longer_its_mute(self):
        participation = await self.start()
        await participation.mute_self()
        self.adapter.state = 'open'  # someone opened it from the meeting
        self.assertTrue(await participation.platform_microphone_changed('open'))
        self.assertFalse(participation.self_muted)
        self.assertTrue(participation.platform_ready)
        self.assertEqual(self.state['microphoneState'], 'open')
        self.assertEqual(self.state['floorState'], 'listening')
        self.assertNotIn('microphoneMutedBy', self.state)
        self.assertEqual(self.events('microphone_unmuted'), [{'by': 'meeting'}])
        # A mute after that is a host's again.
        self.adapter.state = 'muted'
        self.assertTrue(await participation.platform_microphone_changed('muted'))
        self.assertEqual(self.state['microphoneMutedBy'], 'host')
        self.assertEqual(self.state['error'], HOST_MUTE_ERROR)
        self.assertEqual(await participation.unmute_self(), 'muted_by_host')

    async def test_a_host_mute_says_who_and_is_recorded_once(self):
        participation = await self.start()
        self.adapter.state = 'muted'
        self.assertTrue(await participation.platform_microphone_changed('muted'))
        self.assertFalse(await participation.platform_microphone_changed('muted'))
        self.assertEqual(self.state['microphoneMutedBy'], 'host')
        self.assertEqual(self.events('microphone_muted'), [{'by': 'host'}])
        self.adapter.state = 'open'
        await participation.platform_microphone_changed('open')
        self.assertNotIn('microphoneMutedBy', self.state)
        self.assertEqual(self.events('microphone_unmuted'), [])  # the operator's, as before


class ToolTextTests(unittest.TestCase):
    def test_the_tool_takes_one_boolean(self):
        tool = meeting_microphone.SET_MICROPHONE_TOOL
        self.assertEqual(tool['name'], 'set_microphone')
        self.assertEqual(tool['parameters']['properties'], {'muted': {'type': 'boolean'}})
        self.assertEqual(tool['parameters']['required'], ['muted'])
        self.assertTrue(tool['strict'])

    def test_every_outcome_tells_the_backend_what_the_microphone_is_now(self):
        for muted, results in ((True, MUTE_RESULTS), (False, UNMUTE_RESULTS)):
            for outcome, (state, changed, _note) in results.items():
                result = json.loads(microphone_result(muted, outcome))
                self.assertEqual((result['microphone'], result['changed']), (state, changed), outcome)
                self.assertTrue(result['note'])
        self.assertEqual(json.loads(microphone_result(True, 'muted'))['microphone'], 'muted')
        self.assertEqual(json.loads(microphone_result(False, 'open'))['microphone'], 'open')
        # Only a change Smitline made counts as one.
        self.assertEqual({outcome for outcome, result in MUTE_RESULTS.items() if result[1]}, {'muted'})
        self.assertEqual({outcome for outcome, result in UNMUTE_RESULTS.items() if result[1]}, {'open'})
        # A host's mute is said to be the host's, and to stay.
        for muted in (True, False):
            self.assertIn('host', json.loads(microphone_result(muted, 'muted_by_host'))['note'])
        self.assertEqual(json.loads(microphone_result(False, 'muted_by_host'))['microphone'], 'muted')
        self.assertEqual(json.loads(microphone_result(False, 'not_allowed'))['microphone'], 'muted')
        self.assertEqual(json.loads(microphone_result(True, 'no such outcome'))['microphone'], 'open')

    def test_a_browser_meeting_offers_the_tool_and_a_phone_line_does_not(self):
        import dial_in
        from bridge import build_session_config
        from call_brief import CallBrief
        from test_dial_in import ZOOM_INVITE, ZOOM_LINK, meeting_brief
        from runtime_config import RuntimeConfig
        config = build_session_config(RuntimeConfig.from_environ({}))
        responses = config['delegation']['responses']
        self.assertEqual([tool['name'] for tool in responses['tools']], ['leave_meeting', 'set_microphone'])
        self.assertIn(meeting_microphone.MICROPHONE_INSTRUCTIONS, config['instructions'])
        self.assertIn(meeting_microphone.BACKEND_MICROPHONE, responses['instructions'])
        # On a meeting's phone line there is no microphone of its own to mute.
        brief = CallBrief.from_dict(meeting_brief(to=ZOOM_LINK, dialIn={'invite': ZOOM_INVITE}), environ={})
        by_phone = dial_in.voice_config(brief, {})
        self.assertNotIn('set_microphone', str(by_phone['delegation']))
        self.assertNotIn('Microphone:', by_phone['instructions'])

    def test_the_last_exchange_is_what_the_meeting_said_and_the_reply(self):
        pieces = [('meeting', ' Can you'), ('meeting', ' hear us?'), ('agent', ' Yes.'),
                  ('meeting', ' Please mute'), ('meeting', ' yourself.'), ('agent', ' Sure,'),
                  ('agent', ' muting.'), ('meeting', ' So, about Thursday')]
        captions = [{'speaker': speaker, 'text': text} for speaker, text in pieces]
        self.assertEqual(last_exchange(captions), ('Please mute yourself.', 'Sure, muting.'))
        self.assertEqual(last_exchange(captions[:2]), ('', ''))  # it has not replied to anyone
        self.assertEqual(last_exchange([{'speaker': 'agent', 'text': 'Hello.'}]), ('', ''))
        self.assertEqual(last_exchange(None), ('', ''))


class MuteJudgeTests(unittest.IsolatedAsyncioTestCase):
    CAPTIONS = [{'speaker': 'meeting', 'text': 'Please mute yourself.'},
                {'speaker': 'agent', 'text': 'Sure, muting.'}]

    @staticmethod
    def answer(text):
        return {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}]}

    async def test_it_asks_about_the_last_exchange_and_stores_nothing(self):
        asked = []

        async def post(payload):
            asked.append(payload)
            return self.answer('{"mute": true}')
        self.assertTrue(await MuteJudge('key', post=post).asked_to_mute(self.CAPTIONS, 'Smitline AI'))
        self.assertFalse(asked[0]['store'])
        self.assertEqual(asked[0]['input'],
                         'Said in the meeting: Please mute yourself.\nSmitline AI replied: Sure, muting.')
        self.assertTrue(asked[0]['text']['format']['strict'])

    async def test_no_unsure_and_unreachable_leave_the_microphone_as_it_is(self):
        async def no(_payload):
            return self.answer('{"mute": false}')

        async def nonsense(_payload):
            return self.answer('maybe')

        async def down(_payload):
            raise RuntimeError('unreachable')
        for post in (no, nonsense, down):
            self.assertFalse(await MuteJudge('key', post=post).asked_to_mute(self.CAPTIONS, 'Smitline AI'))

    async def test_without_a_reply_to_anyone_nothing_is_asked(self):
        async def post(_payload):
            raise AssertionError('asked')
        self.assertFalse(await MuteJudge('key', post=post).asked_to_mute(self.CAPTIONS[:1], 'Smitline AI'))


def microphone_call(muted, call_id='fc-7'):
    return {'type': 'response.event', 'delegation_id': 'dlg-7', 'event': {
        'type': 'response.output_item.done', 'item': {
            'type': 'function_call', 'call_id': call_id, 'name': 'set_microphone',
            'arguments': json.dumps({'muted': muted})}}}


def words(side, text):
    kind = 'session.input_transcript.delta' if side == 'meeting' else 'session.output_transcript.delta'
    return {'type': kind, 'delta': text}


class FakeJudge:
    """Stands in for the mute check: answers `mute` after `takes` seconds and notes what it was
    asked about."""
    asked = []
    mute = False
    takes = 0

    def __init__(self, _api_key):
        pass

    async def asked_to_mute(self, captions, _name):
        type(self).asked.append(last_exchange(captions))
        mute = type(self).mute
        await asyncio.sleep(type(self).takes)
        return mute


class BridgeMicrophoneTests(unittest.IsolatedAsyncioTestCase):
    """bridge.run_voice with a fake GPT-Live: the backend's set_microphone call and the mute check."""

    async def run_meeting(self, script, adapter=None, mute=False, takes=0):
        import bridge
        from runtime_config import RuntimeConfig
        socket = FakeLiveSocket(bridge)
        record = RecordingArchive()
        state = copy.deepcopy(bridge.state)
        stop = asyncio.Event()
        adapter = adapter or Meeting()
        FakeJudge.asked, FakeJudge.mute, FakeJudge.takes = [], mute, takes
        runtime = RuntimeConfig.from_environ({'SMITLINE_MEETING_INTRO': '0'})
        with patch.object(bridge, 'ClientSession', socket.client), \
                patch.object(bridge, 'record', record), patch.object(bridge, 'state', state), \
                patch.object(bridge, 'stop', stop), patch.object(bridge, 'MuteJudge', FakeJudge), \
                patch.object(bridge, 'MUTE_CHECK_SECONDS', .1), \
                patch('participation.MUTE_SETTLE', 0):
            task = asyncio.create_task(bridge.run_voice(
                IdleSpeaker(), Mic(), None, 'test-only', runtime, adapter))
            try:
                await socket.events.put({'type': 'session.started'})
                await until(lambda: adapter.state == 'open')
                await script(socket, adapter, state, record)
                stop.set()
                await until(lambda: any(e['type'] == 'session.close' for e in socket.sent), 5)
                await socket.events.put({'type': 'session.closed', 'usage': {'seconds': 3}})
                await asyncio.wait_for(task, 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        return socket, record, state

    @staticmethod
    def results(socket):
        """[(call id, the tool result)] sent back to the backend, and how many times it was asked
        to go on."""
        sent = [event['item'] for event in socket.sent if event['type'] == 'response.item.create']
        return ([(item['call_id'], json.loads(item['output'])) for item in sent],
                sum(event['type'] == 'response.create' for event in socket.sent))

    @staticmethod
    def events(record, kind):
        return [details for name, details in record.events if name == kind]

    async def test_the_backend_mutes_and_unmutes_and_is_told_what_happened(self):
        seen = {}

        async def script(socket, adapter, state, record):
            await socket.events.put(microphone_call(True, 'fc-1'))
            await until(lambda: adapter.state == 'muted')
            await until(lambda: self.results(socket)[1] == 1)
            seen['muted'] = (state['microphoneState'], state.get('microphoneMutedBy'), state.get('error'))
            await socket.events.put(microphone_call(False, 'fc-2'))
            await until(lambda: adapter.state == 'open')
            await until(lambda: self.results(socket)[1] == 2)
            seen['open'] = (state['microphoneState'], state.get('microphoneMutedBy'))
        socket, record, _state = await self.run_meeting(script)
        results, continued = self.results(socket)
        self.assertEqual(seen, {'muted': ('muted', 'self', None), 'open': ('open', None)})
        self.assertEqual([(call, result['microphone'], result['changed']) for call, result in results],
                         [('fc-1', 'muted', True), ('fc-2', 'open', True)])
        self.assertEqual(continued, 2)  # the backend goes on after each result
        self.assertEqual(self.events(record, 'microphone_request'),
                         [{'muted': True, 'outcome': 'muted'}, {'muted': False, 'outcome': 'open'}])
        self.assertEqual(self.events(record, 'microphone_muted'), [{'by': 'self'}])
        self.assertEqual(self.events(record, 'microphone_unmuted'), [{'by': 'self', 'why': 'asked'}])

    async def test_the_backend_cannot_open_a_microphone_the_host_muted(self):
        async def script(socket, adapter, state, record):
            adapter.state = 'muted'  # the host mutes it
            await until(lambda: state.get('microphoneMutedBy') == 'host')
            await socket.events.put(microphone_call(False))
            await until(lambda: self.results(socket)[1] == 1)
            await asyncio.sleep(.3)  # and the watch loop does not open it afterwards either
        adapter = Meeting()
        socket, record, state = await self.run_meeting(script, adapter)
        (call, result), = self.results(socket)[0]
        self.assertEqual((call, result['microphone'], result['changed']), ('fc-7', 'muted', False))
        self.assertIn('host', result['note'])
        self.assertEqual(adapter.unmutes, 1)  # only the one at the start
        self.assertEqual(self.events(record, 'microphone_request'),
                         [{'muted': False, 'outcome': 'muted_by_host'}])

    async def test_the_watch_loop_leaves_its_own_mute_alone(self):
        async def script(socket, adapter, state, record):
            await socket.events.put(microphone_call(True))
            await until(lambda: adapter.state == 'muted')
            await asyncio.sleep(.6)  # three readings of the meeting's microphone
            self.assertEqual(state.get('microphoneMutedBy'), 'self')
            self.assertIsNone(state.get('error'))
            self.assertEqual(adapter.unmutes, 1)
        await self.run_meeting(script)

    async def test_a_call_without_true_or_false_changes_nothing(self):
        async def script(socket, adapter, state, record):
            await socket.events.put(microphone_call('yes'))
            await until(lambda: self.results(socket)[1] == 1)
        adapter = Meeting()
        socket, record, _state = await self.run_meeting(script, adapter)
        self.assertEqual((adapter.state, adapter.mutes), ('open', 0))
        self.assertEqual(self.events(record, 'microphone_request'), [{'muted': 'yes', 'outcome': 'failed'}])

    async def test_asked_to_mute_without_its_backend_it_is_muted_by_the_check(self):
        # The voice says "Sure, muting" and hands nothing to its backend.
        async def script(socket, adapter, state, record):
            await socket.events.put(words('meeting', 'Please mute yourself.'))
            await socket.events.put(words('agent', 'Sure, muting now.'))
            await until(lambda: adapter.state == 'muted')
            await until(lambda: self.events(record, 'microphone_request'))
        adapter = Meeting()
        socket, record, state = await self.run_meeting(script, adapter, mute=True)
        self.assertEqual(FakeJudge.asked, [('Please mute yourself.', 'Sure, muting now.')])
        self.assertEqual(adapter.mutes, 1)
        self.assertEqual(self.events(record, 'mute_judged'), [{'mute': True}])
        self.assertEqual(self.events(record, 'microphone_request'),
                         [{'muted': True, 'outcome': 'muted', 'by': 'check'}])
        self.assertEqual(self.results(socket), ([], 0))  # no tool call, so no tool result

    async def test_an_ordinary_reply_is_checked_and_mutes_nothing(self):
        async def script(socket, adapter, state, record):
            await socket.events.put(words('meeting', 'Can you hear us?'))
            await socket.events.put(words('agent', 'Yes, clearly.'))
            await until(lambda: self.events(record, 'mute_judged'))
            await asyncio.sleep(.3)
        adapter = Meeting()
        _socket, record, _state = await self.run_meeting(script, adapter, mute=False)
        self.assertEqual(len(FakeJudge.asked), 1)  # once for a reply, not again and again
        self.assertEqual((adapter.state, adapter.mutes), ('open', 0))
        self.assertEqual(self.events(record, 'microphone_request'), [])

    async def test_a_late_answer_of_the_check_does_not_mute_a_voice_that_has_said_more(self):
        async def script(socket, adapter, state, record):
            await socket.events.put(words('meeting', 'Please mute yourself.'))
            await socket.events.put(words('agent', 'Sure.'))
            await until(lambda: FakeJudge.asked)
            FakeJudge.mute = False  # what the check will say about the next reply
            await socket.events.put(words('meeting', 'Wait, first: what time is the review?'))
            await socket.events.put(words('agent', 'At ten.'))
            await until(lambda: len(self.events(record, 'mute_judged')) == 2)
        adapter = Meeting()
        _socket, record, _state = await self.run_meeting(script, adapter, mute=True, takes=.4)
        self.assertEqual(self.events(record, 'mute_judged'), [{'mute': True}, {'mute': False}])
        self.assertEqual((adapter.state, adapter.mutes), ('open', 0))

    async def test_a_reply_that_came_with_the_backends_call_is_not_checked(self):
        async def script(socket, adapter, state, record):
            await socket.events.put(words('meeting', 'Please mute yourself.'))
            await socket.events.put(words('agent', 'Sure.'))
            await socket.events.put(microphone_call(True))
            await until(lambda: adapter.state == 'muted')
            await asyncio.sleep(.5)
        adapter = Meeting()
        _socket, record, _state = await self.run_meeting(script, adapter, mute=True)
        self.assertEqual(FakeJudge.asked, [])
        self.assertEqual(adapter.mutes, 1)
        self.assertEqual(self.events(record, 'microphone_request'), [{'muted': True, 'outcome': 'muted'}])

    async def test_a_reply_that_came_with_an_unmute_is_not_checked(self):
        async def script(socket, adapter, state, record):
            await socket.events.put(words('meeting', 'You can unmute now.'))
            await socket.events.put(words('agent', 'Okay.'))
            await socket.events.put(microphone_call(False))
            await until(lambda: self.results(socket)[1] == 1)
            await asyncio.sleep(.5)
        adapter = Meeting()
        _socket, record, _state = await self.run_meeting(script, adapter, mute=True)
        self.assertEqual(FakeJudge.asked, [])
        self.assertEqual((adapter.state, adapter.mutes), ('open', 0))
        self.assertEqual(self.events(record, 'microphone_request'),
                         [{'muted': False, 'outcome': 'already_open'}])

    async def test_the_check_waits_for_a_backend_that_is_working(self):
        async def script(socket, adapter, state, record):
            await socket.events.put(words('meeting', 'Please mute yourself.'))
            await socket.events.put(words('agent', 'Sure.'))
            await socket.events.put({'type': 'response.event', 'delegation_id': 'dlg-7',
                                     'event': {'type': 'response.created'}})
            await asyncio.sleep(.5)
            self.assertEqual(FakeJudge.asked, [])
            await socket.events.put(microphone_call(True))
            await until(lambda: adapter.state == 'muted')
            await socket.events.put({'type': 'response.event', 'delegation_id': 'dlg-7',
                                     'event': {'type': 'response.completed', 'response': {}}})
            await asyncio.sleep(.4)
        await self.run_meeting(script, mute=True)
        self.assertEqual(FakeJudge.asked, [])

    async def test_a_reply_nobody_heard_is_not_checked(self):
        # Muted by itself, what the voice says to nobody needs no check: there is nothing to mute.
        async def script(socket, adapter, state, record):
            await socket.events.put(microphone_call(True))
            await until(lambda: adapter.state == 'muted')
            await socket.events.put(words('meeting', 'Stay muted, please.'))
            await socket.events.put(words('agent', 'I am muted.'))
            await asyncio.sleep(.5)
        await self.run_meeting(script, mute=True)
        self.assertEqual(FakeJudge.asked, [])

    async def test_a_question_while_muted_is_answered_through_the_bridge(self):
        answer = base64.b64encode(struct.pack('<480h', *([900] * 480))).decode()

        async def script(socket, adapter, state, record):
            await socket.events.put(microphone_call(True))
            await until(lambda: adapter.state == 'muted')
            await until(lambda: self.results(socket)[1] == 1)
            # What it says about the mute, right after the tool result, opens nothing.
            await socket.events.put({'type': 'session.output_audio.delta', 'delta': answer})
            await asyncio.sleep(.3)
            self.assertEqual(adapter.state, 'muted')
            await asyncio.sleep(1.0)  # past the pause that ends what it said
            await socket.events.put({'type': 'session.input_transcript.delta',
                                     'delta': 'What is seven times eight?',
                                     'start_ms': 9000, 'end_ms': 10000})
            await socket.events.put({'type': 'session.output_audio.delta', 'delta': answer})
            await until(lambda: adapter.state == 'open')
        adapter = Meeting()
        _socket, record, state = await self.run_meeting(script, adapter)
        self.assertEqual(self.events(record, 'microphone_unmuted'), [{'by': 'self', 'why': 'spoken_to'}])


TOGGLE = '''
  <button id="mic" aria-label="{open}">mic</button><button aria-label="{other}">other</button>
  <script>
    window.presses = 0;
    document.querySelector('#mic').onclick = event => {{
      window.presses += 1;
      const mic = event.currentTarget;
      mic.setAttribute('aria-label', mic.getAttribute('aria-label') === '{open}' ? '{muted}' : '{open}');
    }};
  </script>
'''
# For each platform: what its microphone button says while the microphone is open, and while it is
# muted, and a button beside it that is not Smitline's microphone.
PLATFORM_LABELS = {
    'zoom': [('Mute my microphone', 'Unmute my microphone', 'Mute all'),
             ('mute', 'unmute', 'Stop video')],
    'teams': [('Mute mic', 'Unmute mic', 'Mute all'),
              ('Mute (Ctrl+Shift+M)', 'Unmute (Ctrl+Shift+M)', 'Turn camera off'),
              ('Mute microphone', 'Unmute microphone', 'Leave')],
    'meet': [('Turn off microphone', 'Turn on microphone', 'Turn off camera'),
             ('Turn off mic', 'Turn on mic', 'Mute all'),
             ('Turn off microphone (ctrl + d)', 'Turn on microphone (ctrl + d)', 'Leave call')],
}


class MicrophoneOnAPageTests(BrowserCase):
    """Mute, unmute and mute again on a page with each platform's microphone button, in both of its
    states: the adapter alone, then Participation driving it as the set_microphone tool does."""

    def platform(self, name):
        return self.adapter(teams=name == 'teams', meet=name == 'meet')

    async def label(self):
        return await self.page.get_attribute('#mic', 'aria-label')

    async def test_each_platform_mutes_unmutes_and_mutes_again(self):
        for name, labels in PLATFORM_LABELS.items():
            for open_label, muted_label, other in labels:
                with self.subTest(platform=name, label=open_label):
                    await self.page.set_content(TOGGLE.format(open=open_label, muted=muted_label, other=other))
                    adapter = self.platform(name)
                    self.assertEqual(await adapter.get_microphone_state(), 'open')
                    await adapter.mute()
                    self.assertEqual(await adapter.get_microphone_state(), 'muted')
                    self.assertEqual(await self.label(), muted_label)
                    await adapter.unmute()
                    self.assertEqual(await adapter.get_microphone_state(), 'open')
                    self.assertEqual(await self.label(), open_label)
                    await adapter.mute()
                    self.assertEqual(await adapter.get_microphone_state(), 'muted')
                    await adapter.mute()  # asked for what it already is, nothing is pressed
                    self.assertEqual(await self.page.evaluate('window.presses'), 3)

    async def test_each_platform_follows_the_set_microphone_tool(self):
        for name, labels in PLATFORM_LABELS.items():
            open_label, muted_label, other = labels[0]
            with self.subTest(platform=name):
                await self.page.set_content(TOGGLE.format(open=muted_label, muted=open_label, other=other))
                adapter, state, record = self.platform(name), {}, RecordingArchive()
                participation = Participation(adapter, Mic(), state, quiet_seconds=.05, record=record)
                participation.mute_settle = 0
                task = asyncio.create_task(participation.run())
                try:
                    await until(lambda: participation.platform_ready)
                    self.assertEqual(await self.label(), open_label)
                    self.assertEqual(await participation.mute_self(), 'muted')
                    self.assertEqual(await self.label(), muted_label)
                    # What the watch loop reads from the page is not a host mute.
                    self.assertFalse(await participation.platform_microphone_changed(
                        await adapter.get_microphone_state()))
                    self.assertEqual(state['microphoneMutedBy'], 'self')
                    self.assertNotIn('error', state)
                    self.assertEqual(await participation.unmute_self(), 'open')
                    self.assertEqual(await self.label(), open_label)
                    self.assertEqual(await participation.mute_self(), 'muted')
                    self.assertEqual(await self.label(), muted_label)
                    # Spoken to, it unmutes to answer.
                    participation._ack_until = None
                    participation.heard(0, 900)
                    participation.offer(pcm(900, 20))
                    await until(lambda: participation.platform_ready)
                    self.assertEqual(await self.label(), open_label)
                    self.assertEqual(await self.page.evaluate('window.presses'), 5)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_zoom_mutes_itself_under_a_toolbar_that_has_slid_away(self):
        # Zoom hides its toolbar while nothing moves; a mute asked for mid-meeting finds it hidden.
        await self.page.set_content('''
          <style>#bar { display: none }</style>
          <div id="bar"><button id="mic" aria-label="Mute my microphone">mic</button></div>
          <script>
            const mic = document.querySelector('#mic');
            mic.onclick = () => mic.setAttribute('aria-label',
              mic.getAttribute('aria-label').startsWith('Mute') ? 'Unmute my microphone' : 'Mute my microphone');
            let hide;
            document.addEventListener('mousemove', () => {
              document.querySelector('#bar').style.display = 'block';
              clearTimeout(hide);
              hide = setTimeout(() => document.querySelector('#bar').style.display = 'none', 400);
            });
          </script>
        ''')
        adapter = self.platform('zoom')
        for expected in ('muted', 'open', 'muted'):
            await asyncio.sleep(.5)  # the toolbar slides away again
            await (adapter.mute() if expected == 'muted' else adapter.unmute())
            self.assertEqual(await adapter.get_microphone_state(), expected)

    async def test_zoom_says_when_the_host_lets_nobody_unmute_after_its_own_mute(self):
        await self.page.set_content('''
          <button id="mic" aria-label="Mute my microphone">mic</button><p id="notice"></p>
          <script>
            const mic = document.querySelector('#mic');
            mic.onclick = () => {
              if (mic.getAttribute('aria-label').startsWith('Mute')) {
                mic.setAttribute('aria-label', 'Unmute my microphone');
              } else {
                document.querySelector('#notice').innerText =
                  'The host is not allowing participants to unmute themselves';
              }
            };
          </script>
        ''')
        adapter, state = self.platform('zoom'), {}
        participation = Participation(adapter, Mic(), state, record=RecordingArchive())
        participation.mute_settle = 0
        await participation._open_platform_microphone()
        self.assertEqual(await participation.mute_self(), 'muted')
        self.assertEqual(await participation.unmute_self(), 'not_allowed')
        self.assertEqual(state['microphoneState'], 'blocked')
        self.assertEqual(await adapter.get_microphone_state(), 'muted')


class MicrophoneInADailyRoomTests(unittest.IsolatedAsyncioTestCase):
    """The same in one of Smitline's own rooms, where daily-python turns the microphone input on
    and off."""

    async def room(self):
        from daily_room import DailyRoom
        from test_daily_room import ROOM, fake_sdk
        room = DailyRoom(asyncio.Event(), lambda _stage: None, sdk=fake_sdk())
        await room.join(ROOM, 'Smitline AI')
        return room, room.client

    @staticmethod
    def presses(client):
        return [inputs['microphone'].get('isEnabled') for kind, inputs in
                (call for call in client.calls if call[0] == 'update_inputs') if 'microphone' in inputs]

    async def test_the_room_mutes_unmutes_and_mutes_again(self):
        room, client = await self.room()
        self.assertEqual(await room.get_microphone_state(), 'open')
        for expected in ('muted', 'open', 'muted'):
            await (room.mute() if expected == 'muted' else room.unmute())
            self.assertEqual(await room.get_microphone_state(), expected)
        self.assertEqual(self.presses(client), [False, True, False])

    async def test_the_room_follows_the_set_microphone_tool(self):
        room, client = await self.room()
        state, record = {}, RecordingArchive()
        participation = Participation(room, Mic(), state, quiet_seconds=.05, record=record)
        participation.mute_settle = 0
        task = asyncio.create_task(participation.run())
        try:
            await until(lambda: participation.platform_ready)
            self.assertEqual(await participation.mute_self(), 'muted')
            self.assertFalse(client.inputs_now['microphone']['isEnabled'])
            self.assertFalse(await participation.platform_microphone_changed(
                await room.get_microphone_state()))
            self.assertEqual(state['microphoneMutedBy'], 'self')
            self.assertEqual(await participation.unmute_self(), 'open')
            self.assertTrue(client.inputs_now['microphone']['isEnabled'])
            self.assertEqual(await participation.mute_self(), 'muted')
            participation._ack_until = None
            participation.heard(0, 900)
            participation.offer(pcm(900, 20))
            await until(lambda: participation.platform_ready)
            self.assertTrue(client.inputs_now['microphone']['isEnabled'])
            # A room owner who turns it off after that has muted it, and that is not undone.
            client.inputs_now['microphone']['isEnabled'] = False
            self.assertTrue(await participation.platform_microphone_changed(
                await room.get_microphone_state()))
            self.assertEqual(state['microphoneMutedBy'], 'host')
            self.assertEqual(await participation.unmute_self(), 'muted_by_host')
            self.assertFalse(client.inputs_now['microphone']['isEnabled'])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
