"""Waiting on hold with the voice switched off (phone_hold.py), and ringing the owner's phone
(phone_owner.py). The listener here is a fake: hold_listener.py has its own tests."""
import asyncio
import base64
import json
import tempfile
import threading
import time
import unittest
from unittest import mock

import phone_hold
from call_brief import CallBrief, DEFAULT_MAX_HOLD_MINUTES
from call_costs import call_cost
from call_result import result_without_conversation, transcript_text
from call_service import CallError
from dial_in import DialInSession
from phone_hold import HoldBook, resume_input
from phone_line import PhoneSession, SipPhoneSession
from phone_prompts import (
    OWNER_DECLINED, WAIT_ON_HOLD_TOOL, back_from_hold, backend_instructions, delegation_config,
    voice_instructions, waited,
)
from startup_input import MESSAGE_LIMIT
from test_phone import PUBLIC, FakeLive, FakeTwilioSocket, PhoneHarness, brief, until


OWNER_PHONE = '+14155550199'
SPEECH = base64.b64encode(b'\x2a' * 1600).decode()  # 0.2 s of loud model speech


def tool_call(name, call_id='fc-hold', arguments=None):
    return {'type': 'response.event', 'delegation_id': 'dlg-1',
            'event': {'type': 'response.output_item.done',
                      'item': {'type': 'function_call', 'call_id': call_id, 'name': name,
                               'arguments': json.dumps(arguments or {})}}}


def payload(index):
    return base64.b64encode(bytes([index % 256]) * 160).decode()


def parsed(**overrides):
    return CallBrief.from_dict(brief(**overrides))


class StrictLive(FakeLive):
    """Like GPT-Live: no audio before session.started (send_audio drops it), and the session starts
    by itself once the socket is open. test_phone.FakeLive takes audio at any time."""
    dropped = 0

    async def __aenter__(self):
        self.push({'type': 'session.started', 'session': {}})
        return self

    async def send_audio(self, audio):
        if not self.started.is_set():
            StrictLive.dropped += 1
            return False
        return await super().send_audio(audio)

    async def shutdown(self):
        self.push({'type': 'drop'})


class Wake:
    def __init__(self, onset_ms_ago, speech_ms=800):
        self.onset_ms_ago = onset_ms_ago
        self.speech_ms = speech_ms
        self.scores = {}


class FakeListener:
    """Wakes once, on the `wake_on`-th frame after listen(), when a wake is set."""
    name = 'fake'

    def __init__(self):
        self.listening = False
        self.heard = 0       # frames since listen()
        self.frames = 0      # frames in all
        self.wake = None
        self.wake_on = 1
        self.remembered = 0
        self.stats = {'wakes': 0, 'skippedRepeats': 0, 'skippedMusic': 0}

    def listen(self):
        self.listening = True
        self.heard = 0

    def feed(self, frame):
        assert isinstance(frame, bytes) and len(frame) == 160
        self.frames += 1
        if not self.listening:
            return None
        self.heard += 1
        if self.wake is not None and self.heard >= self.wake_on:
            wake, self.wake = self.wake, None
            self.listening = False
            self.stats['wakes'] += 1
            return wake
        return None

    def remember_recording(self):
        self.remembered += 1


class JudgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_it_asks_the_decisions_api_with_the_call_so_far_and_counts_its_tokens(self):
        from hold_judge import DECISIONS_URL, HOLD_JUDGE_MODEL, HoldJudge
        seen = []

        async def post(payload):
            seen.append(payload)
            return {'answers': [{'type': 'choice', 'name': 'line', 'choice': 'hold',
                                 'confidence': 0.97,
                                 'probabilities': [{'value': 'hold', 'probability': 0.97}]}],
                    'usage': {'input_tokens': 232, 'output_tokens': 0,
                              'input_tokens_details': {'cached_tokens': 100}}}
        judge = HoldJudge('key', post=post)
        decided = await judge.decide([('other', 'Northwind Telecom.'), ('agent', 'Hi, calling for Robin.')],
                                     'All of our representatives are busy.')
        self.assertEqual(decided, ('hold', 0.97))
        self.assertEqual((judge.model, DECISIONS_URL),
                         ('gpt-6-luna', 'https://api.openai.com/v1/decisions'))
        self.assertEqual(HOLD_JUDGE_MODEL, 'gpt-6-luna')
        request = seen[0]
        self.assertEqual(request['model'], 'gpt-6-luna')
        self.assertIn('Line: Northwind Telecom.', request['input'])
        self.assertIn('Assistant: Hi, calling for Robin.', request['input'])
        self.assertTrue(request['input'].endswith('All of our representatives are busy.'))
        question = request['questions'][0]
        self.assertEqual((question['type'], question['name']), ('choice', 'line'))
        self.assertEqual([choice['value'] for choice in question['choices']],
                         ['person', 'hold', 'menu', 'other'])
        self.assertIn('in any language', question['instructions'])
        self.assertEqual(judge.tokens, {'input': 232, 'cached': 100, 'output': 0})

    async def test_when_unsure_or_unreachable_it_says_nothing(self):
        from hold_judge import HoldJudge, sure

        async def failing(payload):
            raise RuntimeError('down')

        async def odd(payload):
            return {'answers': [{'name': 'line', 'choice': 'robot', 'confidence': 0.99}]}
        self.assertEqual(await HoldJudge('key', post=failing).decide([], 'Hello?'), (None, 0.0))
        self.assertEqual(await HoldJudge('key', post=odd).decide([], 'Hello?'), (None, 0.0))
        self.assertEqual(sure('hold', 0.97), 'hold')
        self.assertIsNone(sure('hold', 0.55))
        self.assertIsNone(sure(None, 0.99))


class BriefTests(unittest.TestCase):
    def test_max_hold_minutes(self):
        self.assertIsNone(parsed().max_hold_minutes)
        self.assertEqual(parsed().hold_minutes, DEFAULT_MAX_HOLD_MINUTES)
        self.assertNotIn('maxHoldMinutes', parsed().to_dict())
        held = parsed(maxHoldMinutes=120)
        self.assertEqual((held.max_hold_minutes, held.hold_minutes), (120, 120))
        self.assertEqual(CallBrief.from_dict(held.to_dict()), held)
        for bad in (0, 181, '30', True):
            with self.assertRaises(ValueError):
                parsed(maxHoldMinutes=bad)
        with self.assertRaisesRegex(ValueError, 'only for phone calls'):
            CallBrief.from_dict({'channel': 'meeting', 'to': 'https://zoom.us/j/123456789',
                                 'onBehalfOf': 'Robin', 'objective': 'Notes', 'maxHoldMinutes': 30})
        meeting = CallBrief.from_dict({'channel': 'meeting', 'to': 'https://zoom.us/j/123456789',
                                       'onBehalfOf': 'Robin', 'objective': 'Notes'})
        self.assertEqual(meeting.hold_minutes, 0)

    def test_connect_owner(self):
        self.assertFalse(parsed().connect_owner)
        on = parsed(connectOwner=True)
        self.assertTrue(on.connect_owner)
        self.assertIs(on.to_dict()['connectOwner'], True)
        self.assertEqual(CallBrief.from_dict(on.to_dict()), on)
        with self.assertRaises(ValueError):
            parsed(connectOwner='yes')
        with self.assertRaisesRegex(ValueError, 'only for phone calls'):
            CallBrief.from_dict({'channel': 'meeting', 'to': 'https://zoom.us/j/123456789',
                                 'onBehalfOf': 'Robin', 'objective': 'Notes', 'connectOwner': True})


class PromptTests(unittest.TestCase):
    def test_the_hold_tool_and_rules_come_with_calls_that_can_hold(self):
        call = parsed()
        tools = [tool['name'] for tool in delegation_config(call, hold=True)['responses']['tools']]
        self.assertIn('wait_on_hold', tools)
        self.assertNotIn('wait_on_hold', [tool['name'] for tool in
                                          delegation_config(call)['responses']['tools']])
        self.assertTrue(WAIT_ON_HOLD_TOOL['strict'])
        text = voice_instructions(call, hold=True)
        # In simulated calls the voice sat through a whole queue without asking its backend until
        # it was told plainly, as with keys, that only its backend can put the call on hold.
        self.assertIn('Hold: you cannot wait on hold by yourself.', text)
        self.assertIn('only your backend can put the call on hold', text)
        self.assertIn('hand it to your backend right away, saying the call is on hold', text)
        self.assertIn('Say nothing to a hold queue', text)
        self.assertNotIn('Hold:', voice_instructions(call))
        from phone_prompts import opening_cue
        self.assertIn('do not say hello: hand the hold to your backend', opening_cue(call, hold=True))
        self.assertNotIn('hold', opening_cue(call))
        self.assertIn('call wait_on_hold when', backend_instructions(call, hold=True))
        self.assertNotIn('wait_on_hold', backend_instructions(call))

    def test_no_standing_rule_to_greet_whoever_picks_up(self):
        # The 2026-11-02 lesson (test_phone): a standing "greet them when someone picks up" made the
        # voice start over after a quiet "hello?". Phone menus are on for every call now, so their
        # rule speaks only of the person after a menu, and the hold rule of no greeting at all.
        text = voice_instructions(parsed(), hold=True).lower()
        self.assertNotIn('greet them', text)
        self.assertNotIn('pick up', text)
        self.assertIn('a menu never hears your opening', text)

    def test_time_on_hold_in_words(self):
        self.assertEqual(waited(10), 'a few seconds')
        self.assertEqual(waited(70), 'about a minute')
        self.assertEqual(waited(25 * 60 + 10), 'about 25 minutes')
        self.assertEqual(waited(150 * 60), 'about 2.5 hours')

    def test_the_woken_voice_knows_it_was_on_hold_and_both_ways_on(self):
        note = back_from_hold(parsed(), 12 * 60)
        self.assertIn('on hold about 12 minutes ago', note)
        self.assertIn('If a person is talking to you, answer them right away', note)
        self.assertIn('the person you spoke with before the hold, carry on', note)
        self.assertIn('hand it to your backend right away, saying the call is still on hold', note)


class ResumeInputTests(unittest.TestCase):
    def test_the_latest_of_the_call_that_fits_then_why_it_woke(self):
        seed = [{'type': 'message', 'role': 'developer',
                 'content': [{'type': 'input_text', 'text': 'Notes about Robin.'}]}]
        transcript = [{'speaker': 'note', 'text': 'On hold.'}]
        transcript += [{'speaker': 'other' if index % 2 else 'agent', 'text': f'line {index}'}
                       for index in range(400)]
        messages = resume_input(seed, transcript, 'You were on hold.')
        self.assertLessEqual(len(messages), MESSAGE_LIMIT)
        self.assertEqual(messages[0], seed[0])
        self.assertEqual(messages[-1]['role'], 'developer')
        self.assertEqual(messages[-1]['content'][0]['text'], 'You were on hold.')
        self.assertEqual(messages[-2]['content'][0]['text'], 'line 399')
        self.assertEqual(messages[-2]['role'], 'user')
        self.assertEqual(messages[-3]['role'], 'assistant')
        self.assertEqual(messages[-3]['content'][0]['type'], 'output_text')
        self.assertNotIn('On hold.', json.dumps(messages))  # too long ago to fit

    def test_what_happened_on_the_line_is_told_and_is_nobodys_words(self):
        messages = resume_input(None, [{'speaker': 'other', 'text': 'For repairs, press 2.'},
                                       {'speaker': 'note', 'text': 'Pressed 2.'}], 'You were on hold.')
        self.assertEqual([(m['role'], m['content'][0]['text']) for m in messages],
                         [('user', 'For repairs, press 2.'), ('developer', 'Note from your system: Pressed 2.'),
                          ('developer', 'You were on hold.')])

    def test_a_long_line_does_not_crowd_out_the_note(self):
        transcript = [{'speaker': 'other', 'text': 'x' * 100000}]
        messages = resume_input(None, transcript, 'Back.')
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]['content'][0]['text'], 'Back.')


class HoldBookTests(unittest.TestCase):
    def test_counts_every_hold_and_the_one_going_on(self):
        now = [100.0]
        book = HoldBook(clock=lambda: now[0])
        self.assertFalse(book.on_hold)
        book.start('listener')
        now[0] = 160.0
        self.assertEqual(book.current(), 60.0)
        self.assertEqual(book.end(), 60.0)
        book.start('listener')
        now[0] = 190.0
        self.assertEqual((book.times, book.seconds()), (2, 90.0))
        self.assertTrue(book.on_hold)

    def test_counts_the_time_on_hold_with_the_voice_off(self):
        now = [50.0]
        book = HoldBook(clock=lambda: now[0])
        book.voice_off()                   # not on hold: the voice off is not hold time
        now[0] = 100.0
        self.assertEqual(book.voice_off_seconds(), 0.0)
        book.start('listener')
        book.voice_off()                   # switched off at 100
        now[0] = 700.0
        self.assertEqual(book.voice_off_seconds(), 600.0)
        book.voice_on()                    # woken at 700 to check who is talking
        now[0] = 712.0
        self.assertEqual(book.voice_off_seconds(), 600.0)
        book.voice_off()                   # only the loop's recording: off again at 712
        now[0] = 1000.0
        self.assertEqual(book.end(), 900.0)  # the hold ends with the voice off
        self.assertEqual(book.voice_off_seconds(), 888.0)
        now[0] = 1100.0
        book.voice_off()                   # the owner talks with them after the hold: not counted
        now[0] = 1200.0
        self.assertEqual((book.seconds(), book.voice_off_seconds()), (900.0, 888.0))

    def test_a_hold_ended_at_a_moment_past_keeps_only_its_time_off(self):
        now = [0.0]
        book = HoldBook(clock=lambda: now[0])
        book.start('listener')
        book.voice_off()
        now[0] = 50.0
        book.end(40.0)                     # over when they first spoke, ten seconds ago
        self.assertEqual((book.seconds(), book.voice_off_seconds()), (40.0, 40.0))


class SessionKindTests(unittest.TestCase):
    def test_only_relayed_outgoing_calls_hold(self):
        self.assertTrue(PhoneSession.hold_possible)
        self.assertFalse(SipPhoneSession.hold_possible)
        self.assertFalse(DialInSession.hold_possible)
        self.assertFalse(SipPhoneSession.relays_audio)


class HoldTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        self.listener = FakeListener()
        self.h.line.hold_listener_factory = lambda environ: self.listener
        self.h.line.live_factory = StrictLive
        StrictLive.dropped = 0
        confirm = mock.patch.object(phone_hold, 'PICKUP_CONFIRM_SECONDS', 0.2)
        confirm.start()
        self.addCleanup(confirm.stop)

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self, **overrides):
        record, session = await self.h.dial(**overrides)
        ws, live, task = await self.h.connect(record, session)
        await until(lambda: live.started.is_set())
        return record, session, ws, live, task

    async def hold(self, session, live, call_id='fc-hold'):
        live.push(tool_call('wait_on_hold', call_id))
        await until(lambda: session.asleep and session.live is None)

    def frames(self, ws, payloads):
        for item in payloads:
            ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': item}})

    async def wake(self, session, ws, frames=30, onset_ms_ago=200):
        """Someone talks on the line: the listener wakes on the last of `frames` frames."""
        count = len(FakeLive.instances)
        self.listener.wake, self.listener.wake_on = Wake(onset_ms_ago), frames
        payloads = [payload(index) for index in range(frames)]
        self.frames(ws, payloads)
        await until(lambda: len(FakeLive.instances) == count + 1 and not session.asleep)
        return FakeLive.instances[-1], payloads

    def events(self, record, kind):
        return [e['data'] for e in self.h.service.events(record['id']) if e['type'] == kind]

    async def end(self, ws, task, record):
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)
        return await self.h.service.wait(record['id'], timeout=5, owner='local')

    def heard_on(self):
        """The names of the threads the listener hears frames on, from now."""
        threads = set()
        feed = self.listener.feed

        def heard(frame):
            threads.add(threading.current_thread().name)
            return feed(frame)
        self.listener.feed = heard
        return threads

    async def test_the_listener_hears_the_line_on_a_thread_of_its_own(self):
        # Its speech model lets go of Python's lock, so it uses another core than the calls' audio.
        threads = self.heard_on()
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        await self.wake(session, ws)
        self.assertEqual(threads, {'hold-listener'})
        self.assertEqual(self.events(record, 'call.hold_wake')[0]['wake'], 1)
        await self.end(ws, task, record)

    async def test_with_the_thread_off_the_listener_hears_on_the_calls_loop(self):
        self.h.env['SMITLINE_HOLD_LISTENER_THREAD'] = '0'
        threads = self.heard_on()
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        await self.wake(session, ws)
        self.assertEqual(threads, {threading.current_thread().name})
        await self.end(ws, task, record)

    async def test_a_wake_that_comes_back_late_counts_the_frames_since(self):
        # The listener woke on frame 6 and the line has given 10: the 4 frames (80 ms) since go
        # into the onset, so the replay still starts just before the person spoke.
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        session._hold_fed = 10
        wake = Wake(200)
        session._heard_hold(wake, 6)
        self.assertEqual(session._wake_why[1].onset_ms_ago, 280)
        self.assertEqual(wake.onset_ms_ago, 200)  # the listener's own Wake is left as it was
        await until(lambda: not session.asleep)
        await self.end(ws, task, record)

    def test_a_listeners_wake_moves_back_whole(self):
        from hold_listener import Wake as ListenerWake
        wake = ListenerWake(onset_ms_ago=200, speech_ms=800, scores={'vad': 0.9})
        later = phone_hold._later(wake, 80)
        self.assertEqual((later.onset_ms_ago, later.speech_ms, later.scores), (280, 800, {'vad': 0.9}))
        self.assertEqual(wake.onset_ms_ago, 200)

    async def test_a_listener_that_breaks_on_its_thread_breaks_the_call_as_before(self):
        # As when it ran on the loop: the call says why it broke and hangs up, rather than
        # staying on hold with nothing listening.
        def broken(frame):
            raise RuntimeError('the model went away')
        self.listener.feed = broken
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        self.frames(ws, [payload(index) for index in range(5)])
        await asyncio.wait_for(task, 5)
        final = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(final['endReason'], 'error')
        self.assertEqual(self.events(record, 'call.error'), [{'detail': 'The call broke (RuntimeError).'}])

    async def test_a_call_that_can_hold_has_the_tool_and_the_rule(self):
        record, session, ws, live, task = await self.call()
        tools = [tool['name'] for tool in live.config['delegation']['responses']['tools']]
        self.assertIn('wait_on_hold', tools)
        self.assertIn('Hold: you cannot wait on hold by yourself.', live.config['instructions'])
        await self.end(ws, task, record)

    async def test_a_queue_saying_so_puts_the_call_on_hold(self):
        # In simulated calls GPT-Live never asked to wait on hold: the line's words decide.
        record, session, ws, live, task = await self.call()
        self.h.judge.kinds = ['hold']
        with mock.patch.object(phone_hold, 'JUDGE_QUIET', 0.05):
            live.push({'type': 'session.input_transcript.delta',
                       'delta': 'All of our representatives are busy helping other customers.'})
            await until(lambda: session.asleep and session.live is None)
        self.assertEqual(self.h.judge.asked, ['All of our representatives are busy helping other customers.'])
        self.assertEqual(self.events(record, 'call.on_hold'),
                         [{'times': 1, 'by': 'line', 'detector': 'fake', 'why': 'words'}])
        self.assertEqual(self.events(record, 'call.line_judged'),
                         [{'kind': 'hold', 'confidence': 0.95, 'waking': False}])
        self.assertTrue(live.close_requested)
        await self.end(ws, task, record)

    async def test_a_menu_or_a_person_talking_is_not_a_hold(self):
        record, session, ws, live, task = await self.call()
        with mock.patch.object(phone_hold, 'JUDGE_QUIET', 0.05):
            for kind, words in (('menu', 'For billing, press two.'),
                                ('person', 'Hi, this is Dana, how can I help?'),
                                ('other', 'Hmm okay.')):
                self.h.judge.kinds = [kind]
                live.push({'type': 'session.input_transcript.delta', 'delta': words})
                await until(lambda: self.h.judge.asked and self.h.judge.asked[-1] == words)
                await asyncio.sleep(0.05)
        self.assertFalse(session.holdbook.on_hold)
        self.assertFalse(live.close_requested)
        await self.end(ws, task, record)

    async def test_hold_music_puts_the_call_on_hold(self):
        record, session, ws, live, task = await self.call()
        loud = base64.b64encode(b'\x2a' * 160).decode()
        with mock.patch.object(phone_hold, 'MUSIC_HOLD_SECONDS', 0.5), \
                mock.patch.object(phone_hold, 'VOICE_QUIET_FOR_HOLD', 0.1):
            session.started_at = time.monotonic()
            for _ in range(60):
                ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': loud}})
                await asyncio.sleep(0.02)
                if session.asleep:
                    break
            await until(lambda: session.asleep and session.live is None)
        self.assertEqual(self.events(record, 'call.on_hold')[0]['why'], 'music')
        await self.end(ws, task, record)

    async def test_line_hiss_is_not_hold_music(self):
        from test_barge_in import QUIET
        record, session, ws, live, task = await self.call()
        hiss = base64.b64encode(QUIET).decode()  # about -55 dB: a quiet line, not music
        with mock.patch.object(phone_hold, 'MUSIC_HOLD_SECONDS', 0.5),                 mock.patch.object(phone_hold, 'VOICE_QUIET_FOR_HOLD', 0.1):
            session.started_at = time.monotonic() - 5
            for _ in range(60):  # longer than the stretch music needs
                ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': hiss}})
            await until(lambda: session._frames_since_words >= 60)
            await asyncio.sleep(0.1)
        self.assertFalse(session.holdbook.on_hold)
        await self.end(ws, task, record)

    async def test_a_short_burst_after_a_long_quiet_is_not_hold_music(self):
        # The clock says long since words, but only a moment of the line was heard: a burst of
        # sound must not pass for a whole stretch of music.
        record, session, ws, live, task = await self.call()
        loud = base64.b64encode(b'*' * 160).decode()
        with mock.patch.object(phone_hold, 'MUSIC_HOLD_SECONDS', 0.5),                 mock.patch.object(phone_hold, 'VOICE_QUIET_FOR_HOLD', 0.1):
            session.started_at = time.monotonic() - 5
            for _ in range(10):  # 0.2 s of sound
                ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': loud}})
            await until(lambda: session._frames_since_words >= 10)
            await asyncio.sleep(0.1)
        self.assertFalse(session.holdbook.on_hold)
        self.assertEqual(self.events(record, 'call.on_hold'), [])
        await self.end(ws, task, record)

    async def test_after_a_wake_the_judge_tells_a_person_from_the_hold_loop(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        with mock.patch.object(phone_hold, 'JUDGE_QUIET', 0.05), \
                mock.patch.object(phone_hold, 'PICKUP_CONFIRM_SECONDS', 30):
            # The loop's next announcement: back to waiting, and remembered.
            woken, _payloads = await self.wake(session, ws)
            self.h.judge.kinds = ['hold']
            woken.push({'type': 'session.input_transcript.delta',
                        'delta': 'Your call is important to us.'})
            await until(lambda: woken.close_requested and session.asleep and session.live is None)
            self.assertEqual(self.listener.remembered, 1)
            self.assertTrue(session.holdbook.on_hold)
            # Someone picking up: the hold is over at once, without waiting to be sure.
            again, _payloads = await self.wake(session, ws, frames=5)
            self.h.judge.kinds = ['person']
            again.push({'type': 'session.input_transcript.delta',
                        'delta': 'Thanks for holding, this is Dana.'})
            await until(lambda: not session.holdbook.on_hold)
        self.assertEqual(self.events(record, 'call.hold_ended')[0]['by'], 'person')
        self.assertEqual([e['kind'] for e in self.events(record, 'call.line_judged')], ['hold', 'person'])
        await self.end(ws, task, record)

    def hold_clock(self, session):
        """The hold book's clock, moved by hand from the real one (the call's watchdog reads it).
        It starts on a whole second, so whole seconds added to it subtract back exactly."""
        now = [float(int(time.monotonic()))]
        session.holdbook.clock = lambda: now[0]
        return now

    async def test_the_usage_says_how_long_the_voice_was_off_on_hold(self):
        record, session, ws, live, task = await self.call()
        now = self.hold_clock(session)
        start = now[0]
        await self.hold(session, live)
        now[0] = start + 600
        with mock.patch.object(phone_hold, 'JUDGE_QUIET', 0.05), \
                mock.patch.object(phone_hold, 'PICKUP_CONFIRM_SECONDS', 30):
            woken, _payloads = await self.wake(session, ws)
            now[0] = start + 612       # the woken voice hears the loop's recording for 12 s
            self.h.judge.kinds = ['hold']
            woken.push({'type': 'session.input_transcript.delta',
                        'delta': 'Your call is important to us.'})
            await until(lambda: woken.close_requested and session.asleep and session.live is None)
        now[0] = start + 900
        done = await self.end(ws, task, record)
        self.assertEqual(done['usage']['holdSeconds'], 900)
        self.assertEqual(done['usage']['holdVoiceOffSeconds'], 888)

    async def test_a_voice_left_on_while_on_hold_is_no_time_with_the_voice_off(self):
        def unavailable(environ):
            raise RuntimeError('model files are missing')
        self.h.line.hold_listener_factory = unavailable
        record, session, ws, live, task = await self.call()
        now = self.hold_clock(session)
        live.push(tool_call('wait_on_hold'))
        await until(lambda: session.holdbook.on_hold)
        now[0] += 300
        done = await self.end(ws, task, record)
        self.assertEqual(done['usage']['holdSeconds'], 300)
        self.assertEqual(done['usage']['holdVoiceOffSeconds'], 0)

    async def test_an_unsure_answer_changes_nothing(self):
        record, session, ws, live, task = await self.call()
        self.h.judge.kinds = [('hold', 0.55)]
        with mock.patch.object(phone_hold, 'JUDGE_QUIET', 0.05):
            live.push({'type': 'session.input_transcript.delta', 'delta': 'Please wait a moment.'})
            await until(lambda: self.events(record, 'call.line_judged'))
            await asyncio.sleep(0.1)
        self.assertEqual(self.events(record, 'call.line_judged'),
                         [{'kind': 'hold', 'confidence': 0.55, 'waking': False}])
        self.assertFalse(session.holdbook.on_hold)
        self.assertFalse(live.close_requested)
        await self.end(ws, task, record)

    async def test_the_judge_can_be_turned_off(self):
        self.h.env['SMITLINE_HOLD_JUDGE_MODEL'] = 'off'
        record, session, ws, live, task = await self.call()
        self.h.judge.kinds = ['hold']
        with mock.patch.object(phone_hold, 'JUDGE_QUIET', 0.05):
            live.push({'type': 'session.input_transcript.delta', 'delta': 'Please stay on the line.'})
            await asyncio.sleep(0.3)
        self.assertEqual(self.h.judge.asked, [])
        self.assertFalse(session.holdbook.on_hold)
        await self.end(ws, task, record)

    async def test_the_judges_tokens_are_in_the_usage_and_the_cost(self):
        record, session, ws, live, task = await self.call()
        self.h.judge.kinds = ['other']
        self.h.judge.tokens = {'input': 1200, 'cached': 0, 'output': 30}
        with mock.patch.object(phone_hold, 'JUDGE_QUIET', 0.05):
            live.push({'type': 'session.input_transcript.delta', 'delta': 'Hello there friend.'})
            await until(lambda: self.h.judge.asked)
        done = await self.end(ws, task, record)
        self.assertEqual(done['usage']['holdJudgeTokens'], {'input': 1200, 'output': 30})
        self.assertEqual(done['usage']['holdJudgeModel'], 'fake-judge')
        kinds = [item['kind'] for item in done['cost']['items']]
        self.assertIn('hold_judge', kinds)

    async def test_on_hold_the_voice_is_switched_off_and_the_line_kept(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        self.assertTrue(live.close_requested)
        self.assertTrue(self.listener.listening)
        stored = self.h.store.get(record['id'])['hold']
        self.assertEqual((stored['onHold'], stored['times'], stored['detector']), (True, 1, 'fake'))
        self.assertIn('since', stored)
        self.assertIn({'speaker': 'note', 'text': 'On hold.'}, session.ctx.transcript)
        self.assertEqual(self.events(record, 'call.on_hold'),
                         [{'times': 1, 'by': 'voice', 'detector': 'fake'}])
        before = len(live.audio)
        self.frames(ws, [payload(index) for index in range(10)])
        await until(lambda: self.listener.frames >= 10)
        self.assertEqual(len(live.audio), before)  # nothing goes to the closed voice
        self.assertEqual(len(FakeLive.instances), 1)
        self.assertEqual(session.voice_seconds(), 33)  # the closed session's seconds count
        # Closing the voice on purpose is not the call ending, whatever reason GPT-Live gives.
        self.assertIsNone(session.end_reason)
        self.assertIsNone(session.error_detail)
        done = await self.end(ws, task, record)
        self.assertEqual(done['endReason'], 'remote_hangup')
        self.assertEqual(done['usage']['voiceSeconds'], 33)
        self.assertIn('holdSeconds', done['usage'])
        self.assertFalse(done['hold']['onHold'])

    async def test_someone_talking_wakes_the_voice_with_their_first_words(self):
        record, session, ws, live, task = await self.call()
        live.push({'type': 'session.input_transcript.delta', 'delta': 'Please hold.',
                   'start_ms': 0, 'end_ms': 500})
        await until(lambda: session._other_turn)
        await self.hold(session, live)
        woken, payloads = await self.wake(session, ws, frames=30, onset_ms_ago=200)
        # From 300 ms before they started (200 ms ago): the last 25 frames, then the line live.
        # GPT-Live takes no audio before its session started: none of it was lost waiting.
        self.assertEqual(woken.audio, payloads[5:])
        self.assertEqual(StrictLive.dropped, 0)
        later = [payload(100 + index) for index in range(5)]
        self.frames(ws, later)
        await until(lambda: len(woken.audio) == 30)
        self.assertEqual(woken.audio[25:], later)
        # It starts with the call so far and why it woke; no opening cue.
        start = woken.config['input']
        self.assertIn('You put this call on hold', start[-1]['content'][0]['text'])
        self.assertIn({'type': 'message', 'role': 'user',
                       'content': [{'type': 'input_text', 'text': 'Please hold.'}]}, start)
        self.assertEqual(woken.appends, [])
        self.assertEqual(len(self.events(record, 'call.hold_wake')), 1)
        # The voice answers: someone is there, and the hold is over.
        woken.push({'type': 'session.output_audio.delta', 'delta': SPEECH})
        await until(lambda: not session.holdbook.on_hold)
        self.assertEqual(self.events(record, 'call.hold_ended')[0]['by'], 'person')
        self.assertIn({'speaker': 'note', 'text': 'Someone picked up after a few seconds on hold.'},
                      session.ctx.transcript)
        stored = self.h.store.get(record['id'])['hold']
        self.assertEqual((stored['onHold'], stored['wakes']), (False, 1))
        self.assertNotIn('since', stored)
        done = await self.end(ws, task, record)
        self.assertEqual(done['usage']['voiceSeconds'], 66)  # both sessions' seconds (33 each)

    async def test_a_recording_sends_it_back_to_waiting_and_is_remembered(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        woken, _payloads = await self.wake(session, ws)
        woken.push(tool_call('wait_on_hold', 'fc-hold-2'))
        await until(lambda: woken.close_requested and session.asleep and session.live is None)
        self.assertEqual(self.listener.remembered, 1)
        self.assertTrue(self.listener.listening)
        self.assertEqual(self.events(record, 'call.hold_rewait'), [{'why': 'recording'}])
        self.assertTrue(session.holdbook.on_hold)
        self.assertEqual((session.holdbook.times, session.holdbook.wakes), (1, 1))
        # And it wakes again for the next one.
        again, _payloads = await self.wake(session, ws, frames=5)
        self.assertEqual(len(FakeLive.instances), 3)
        self.assertEqual(session.holdbook.wakes, 2)
        await self.end(ws, task, record)

    async def test_okay_to_a_recording_then_back_on_hold_is_not_a_pickup(self):
        self.h.env['SMITLINE_OWNER_PHONE'] = OWNER_PHONE
        record, session, ws, live, task = await self.call(connectOwner=True)
        await self.hold(session, live)
        woken, _payloads = await self.wake(session, ws)
        woken.push({'type': 'session.output_audio.delta', 'delta': SPEECH})  # "okay"
        await until(lambda: session._waking and session._waking['spoke_at'] is not None)
        woken.push(tool_call('wait_on_hold', 'fc-hold-2'))
        await until(lambda: woken.close_requested and session.asleep and session.live is None)
        await asyncio.sleep(0.4)  # longer than the pickup takes to be sure
        self.assertTrue(session.holdbook.on_hold)
        self.assertEqual(self.listener.remembered, 1)
        self.assertEqual(self.events(record, 'call.hold_ended'), [])
        self.assertFalse(any(line['text'].startswith('Someone picked up')
                             for line in session.ctx.transcript))
        self.assertEqual([c for c in self.h.twilio.created if c['to'] == OWNER_PHONE], [])
        await self.end(ws, task, record)

    async def test_a_pickup_counts_from_when_the_voice_first_spoke(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        woken, _payloads = await self.wake(session, ws)
        woken.push({'type': 'session.output_audio.delta', 'delta': SPEECH})
        await until(lambda: session._waking and session._waking['spoke_at'] is not None)
        spoke = session._waking['spoke_at']
        self.assertTrue(session.holdbook.on_hold)  # not yet: it may still go back on hold
        await until(lambda: not session.holdbook.on_hold)
        on_hold = session.holdbook.ended_seconds
        self.assertLess(abs((spoke - session.holdbook.clock()) + 0.2 + on_hold - on_hold), 1)
        self.assertEqual(self.events(record, 'call.hold_ended')[0]['by'], 'person')
        await self.end(ws, task, record)

    async def test_a_voice_that_never_says_it_closed_is_cut_off(self):
        class Mute(StrictLive):
            async def close(self):
                if self is not FakeLive.instances[0]:
                    return await super().close()
                self.close_requested = True  # the first one: no session.closed ever comes

        self.h.line.live_factory = Mute
        record, session, ws, live, task = await self.call()
        with mock.patch.object(phone_hold, 'SLEEP_CLOSE_TIMEOUT', 0.2):
            live.push(tool_call('wait_on_hold'))
            await until(lambda: session.asleep and session.live is None)
        self.assertTrue(live.close_requested)
        self.assertIsNone(session.end_reason)
        self.assertIsNone(session.error_detail)
        woken, _payloads = await self.wake(session, ws)  # and it still wakes
        self.assertIsNot(woken, live)
        await self.end(ws, task, record)

    async def test_lines_do_not_run_across_a_sleep(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        woken, _payloads = await self.wake(session, ws)
        woken.push({'type': 'session.input_transcript.delta', 'delta': 'Your call is important to us.',
                    'start_ms': 0, 'end_ms': 2000})
        await until(lambda: session.joiner.parts)
        woken.push(tool_call('wait_on_hold', 'fc-hold-2'))
        await until(lambda: session.asleep and session.live is None)
        self.assertIn({'speaker': 'other', 'text': 'Your call is important to us.'},
                      session.ctx.transcript)
        again, _payloads = await self.wake(session, ws, frames=5)
        start = json.dumps(again.config['input'])
        self.assertIn('Your call is important to us.', start)
        again.push({'type': 'session.input_transcript.delta', 'delta': 'Hi, this is Dana.',
                    'start_ms': 0, 'end_ms': 900})
        await until(lambda: session.joiner.parts)
        done = await self.end(ws, task, record)
        others = [line['text'] for line in done['result']['transcript'] if line['speaker'] == 'other']
        self.assertEqual(others, ['Your call is important to us.', 'Hi, this is Dana.'])

    async def test_a_woken_voice_that_hears_only_music_goes_back_to_waiting(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        with mock.patch.object(phone_hold, 'WAKE_GUARD_SECONDS', 0.3), \
                mock.patch.object(phone_hold, 'WAKE_QUIET_SECONDS', 0.2), \
                mock.patch.object(phone_hold, 'WAKE_GUARD_POLL', 0.05):
            woken, _payloads = await self.wake(session, ws)
            await until(lambda: woken.close_requested and session.asleep)
        self.assertEqual(self.events(record, 'call.hold_rewait'), [{'why': 'quiet'}])
        self.assertEqual(self.listener.remembered, 0)  # music is not remembered as a recording
        self.assertTrue(session.holdbook.on_hold)
        await self.end(ws, task, record)

    async def test_a_hold_nobody_answers_ends_at_max_hold_minutes(self):
        record, session, ws, live, task = await self.call(maxHoldMinutes=1)
        await self.hold(session, live)
        session.holdbook.since -= 61  # a minute on hold already
        await asyncio.wait_for(task, 5)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['endReason'], 'hold_timeout')
        # The call's length is its connected time, not the voice's seconds (it was off on hold).
        self.assertEqual(done['result']['durationSeconds'], done['usage']['phoneSeconds'])
        self.assertEqual(done['result']['outcome'], 'not_reached')
        self.assertEqual(done['result']['summary'],
                         'Nobody picked up after about a minute on hold; Smitline hung up.')
        self.assertTrue(done['hold']['timedOut'])
        self.assertIn(('CA123', {'status': 'completed'}), self.h.twilio.updates)

    async def test_time_on_hold_does_not_count_toward_max_minutes(self):
        record, session, ws, live, task = await self.call()
        session.started_at = time.monotonic() - 700
        session.holdbook.ended_seconds = 600
        self.assertAlmostEqual(session.talk_seconds(), 100, delta=1)
        await self.end(ws, task, record)

    async def test_while_on_hold_there_are_no_prompts_or_quiet_hang_ups(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        session.last_activity -= 120  # long quiet: would prompt and hang up on a live call
        session._unanswered = 5
        await asyncio.sleep(1.3)
        self.assertFalse(session._hanging_up)
        self.assertTrue(session.holdbook.on_hold)
        await self.end(ws, task, record)

    async def test_notes_for_the_voice_wait_until_it_wakes(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        self.assertTrue(await self.h.line.instruct(record['id'], 'Ask for the reference number.'))
        woken, _payloads = await self.wake(session, ws)
        await until(lambda: any('reference number' in text for _kind, text in woken.appends))
        self.assertEqual(session._held_notes, [])
        await self.end(ws, task, record)

    async def closing(self, **overrides):
        """A call going on hold whose voice, told to close, takes its time."""
        class Slow(StrictLive):
            async def close(self):
                self.close_requested = True
        self.h.line.live_factory = Slow
        return await self.call(**overrides)

    async def test_a_key_press_that_ends_as_the_voice_closes_is_told_to_the_next_one(self):
        record, session, ws, live, task = await self.closing(phoneMenus=True)
        session.works_menus = lambda: False  # the voice's backend presses the keys
        sent, played = asyncio.Event(), asyncio.Event()

        async def send_keys(keys):
            sent.set()
            await played.wait()
        session._send_keys = send_keys
        live.push(tool_call('press_keys', 'fc-keys', {'keys': '2'}))
        await sent.wait()
        live.push(tool_call('wait_on_hold'))
        await until(lambda: live.close_requested)
        played.set()
        await until(lambda: live.refused)
        self.assertEqual((live.refused[0][0], live.outputs), ('fc-keys', []))
        live.push({'type': 'session.closed', 'reason': 'close_requested', 'usage': {'seconds': 9}})
        await until(lambda: session.live is None)
        woken, _payloads = await self.wake(session, ws)
        self.assertIn('Note from your system: Pressed 2.', json.dumps(woken.config['input']))
        self.assertEqual(woken.outputs, [])  # it never asked for a key
        ws.push({'event': 'stop'})
        await until(lambda: woken.close_requested)
        woken.push({'type': 'drop'})
        await asyncio.wait_for(task, 6)

    async def test_notes_wait_for_the_next_voice_while_this_one_closes(self):
        record, session, ws, live, task = await self.closing()
        live.push(tool_call('wait_on_hold'))
        await until(lambda: live.close_requested)
        self.assertIs(session.live, live)
        self.assertTrue(await self.h.line.instruct(record['id'], 'Ask for the reference number.'))
        self.assertEqual(live.refused, [])
        live.push({'type': 'drop'})
        await until(lambda: session.live is None)
        woken, _payloads = await self.wake(session, ws)
        await until(lambda: any('reference number' in text for _kind, text in woken.appends))
        ws.push({'event': 'stop'})
        await until(lambda: woken.close_requested)
        woken.push({'type': 'drop'})
        await asyncio.wait_for(task, 6)

    async def test_an_answer_not_told_before_a_hold_is_told_after_it(self):
        record, session, ws, live, task = await self.call(canDo='look things up')
        session._agent_speaking = lambda: True  # no pause to tell it in
        note = {'request': 'r1', 'kind': 'done', 'say': 'The number is 5512.', 'text': 'Tell them: 5512.',
                'closes': True}
        self.assertTrue(await session.deliver(note))
        self.assertTrue(live.appends)
        await self.hold(session, live)
        await until(lambda: session._held_notes)
        self.assertEqual(session._held_notes, [('deliver', note)])
        woken, _payloads = await self.wake(session, ws)
        await until(lambda: any('5512' in text for _kind, text in woken.appends))
        await self.end(ws, task, record)

    async def test_a_woken_voice_that_fails_to_start_is_tried_once_more(self):
        class Flaky(StrictLive):
            fails = 1

            async def __aenter__(self):
                if not 2 <= len(FakeLive.instances) <= 1 + Flaky.fails:
                    return await super().__aenter__()
                self.push({'type': 'error', 'error': {'type': 'server_error', 'code': 'internal_error'}})
                return self
        self.h.line.live_factory = Flaky
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        self.listener.wake, self.listener.wake_on = Wake(200), 30
        payloads = [payload(index) for index in range(30)]
        self.frames(ws, payloads)
        await until(lambda: len(FakeLive.instances) == 3 and not session.asleep)
        woken = FakeLive.instances[-1]
        self.assertIs(session.live, woken)
        self.assertEqual(woken.audio, payloads[-len(woken.audio):])  # what they said reached it
        self.assertTrue(woken.audio)
        await self.hold(session, woken, 'fc-hold-2')
        Flaky.fails = 9  # and one that fails twice ends the call
        self.listener.wake, self.listener.wake_on = Wake(200), 5
        self.frames(ws, payloads[:5])
        await asyncio.wait_for(task, 3)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(len(FakeLive.instances), 5)
        self.assertEqual(self.events(record, 'call.error'),
                         [{'detail': 'The voice session could not start again (internal_error).'}])
        self.assertEqual(done['endReason'], 'error')

    async def test_ending_on_hold_hangs_up_without_a_goodbye(self):
        record, session, ws, live, task = await self.call()
        await self.hold(session, live)
        await self.h.service.end(record['id'], owner='local')
        await asyncio.wait_for(task, 3)
        self.assertIn(('CA123', {'status': 'completed'}), self.h.twilio.updates)
        self.assertEqual(len(FakeLive.instances), 1)

    async def test_without_a_listener_the_voice_stays_on_and_waits(self):
        def unavailable(environ):
            raise RuntimeError('model files are missing')
        self.h.line.hold_listener_factory = unavailable
        record, session, ws, live, task = await self.call()
        live.push(tool_call('wait_on_hold'))
        await until(lambda: live.outputs)
        output = json.loads(live.outputs[0][1])
        self.assertEqual((output['ok'], output['waiting']), (True, True))
        self.assertFalse(live.close_requested)
        self.assertFalse(session.asleep)
        self.assertIsNone(self.h.store.get(record['id'])['hold']['detector'])
        self.assertEqual(self.events(record, 'call.hold_listener_unavailable'),
                         [{'reason': 'model files are missing'}])
        # What it says right away ("sure, I'll hold") does not end the hold.
        live.push({'type': 'session.output_audio.delta', 'delta': SPEECH})
        await asyncio.sleep(0.1)
        self.assertTrue(session.holdbook.on_hold)
        with mock.patch.object(phone_hold, 'VOICE_HOLD_SETTLE', 0):
            live.push({'type': 'session.output_audio.delta', 'delta': SPEECH})
            await until(lambda: not session.holdbook.on_hold)
        await self.end(ws, task, record)

    async def test_the_agent_hears_at_once_when_the_call_goes_on_hold(self):
        record, session, ws, live, task = await self.call()
        cursor = self.h.service.events(record['id'])[-1]['id']
        waiter = asyncio.create_task(self.h.service.wait(record['id'], owner='local', timeout=30,
                                                         since=cursor))
        await asyncio.sleep(0.05)
        live.push(tool_call('wait_on_hold'))
        found = await asyncio.wait_for(waiter, 3)
        self.assertTrue(found['hold']['onHold'])
        self.assertIn({'speaker': 'note', 'text': 'On hold.'},
                      [{key: line[key] for key in ('speaker', 'text')}
                       for line in found['live']['transcript']])
        await self.end(ws, task, record)


class OwnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        self.h.env['SMITLINE_OWNER_PHONE'] = OWNER_PHONE
        self.listener = FakeListener()
        self.h.line.hold_listener_factory = lambda environ: self.listener
        self.h.line.live_factory = StrictLive
        confirm = mock.patch.object(phone_hold, 'PICKUP_CONFIRM_SECONDS', 0.2)
        confirm.start()
        self.addCleanup(confirm.stop)

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self, **overrides):
        record, session = await self.h.dial(**overrides)
        ws, live, task = await self.h.connect(record, session)
        await until(lambda: live.started.is_set())
        return record, session, ws, live, task

    def events(self, record, kind):
        return [e['data'] for e in self.h.service.events(record['id']) if e['type'] == kind]

    def owner_calls(self):
        return [call for call in self.h.twilio.created if call['to'] == OWNER_PHONE]

    async def test_connect_owner_rings_them_once_someone_picks_up(self):
        record, session, ws, live, task = await self.call(connectOwner=True)
        live.push(tool_call('wait_on_hold'))
        await until(lambda: session.asleep and session.live is None)
        self.assertEqual(self.owner_calls(), [])  # not while on hold
        self.listener.wake, self.listener.wake_on = Wake(100), 3
        for index in range(3):
            ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': payload(index)}})
        await until(lambda: len(FakeLive.instances) == 2 and not session.asleep)
        woken = FakeLive.instances[-1]
        woken.push({'type': 'session.output_audio.delta', 'delta': SPEECH})
        await until(lambda: any('may put Robin on the line' in text for _kind, text in woken.appends))
        self.assertEqual(self.owner_calls(), [])  # not before they agree
        self.h.judge.kinds.append('person')
        woken.push({'type': 'session.input_transcript.delta', 'delta': 'Sure, put them on.'})
        await until(lambda: self.owner_calls())
        call = self.owner_calls()[0]
        self.assertEqual(call['from_'], '+15005550006')
        self.assertIn('Hi Robin, it is Smitline.', call['twiml'])
        self.assertIn('is on the line for you. Press 1 to talk to them now.', call['twiml'])
        self.assertTrue(call['status_callback'].endswith(f'/twilio/owner-status/{record["id"]}'))
        self.assertEqual(self.events(record, 'call.owner_ringing'), [{'why': 'pickup'}])
        await until(lambda: any('getting Robin on the line' in text for _kind, text in woken.appends))
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)

    async def test_pressing_1_connects_them_and_the_voice_comes_back_when_they_leave(self):
        record, session, ws, live, task = await self.call()
        self.assertEqual(await self.h.service.transfer(record['id'], owner='local'),
                         {'transferred': False, 'ringing': True})
        twiml = self.h.line.owner_answer(record['id'], {'Digits': '1'}, PUBLIC)
        self.assertIn('<Stream', twiml)
        self.assertIn('<Parameter name="leg" value="owner"/>', twiml)
        self.assertIn(session.owner_token, twiml)
        self.assertNotIn(session.token, twiml)  # never the call's own token
        self.assertIsNone(self.h.line.claim_owner(record['id'], session.token))
        self.assertIs(self.h.line.claim_owner(record['id'], session.owner_token), session)
        owner_ws = FakeTwilioSocket()
        owner_task = asyncio.create_task(session.run_owner_leg(owner_ws, {'streamSid': 'MZ9'}))
        await until(lambda: session._owner_on_line() and session.live is None)
        self.assertTrue(live.close_requested)  # the voice is off while they talk
        self.assertEqual(self.events(record, 'call.owner_connected'), [{}])
        # The person, to the owner.
        ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': 'cGVyc29u'}})
        await until(lambda: any(m.get('media', {}).get('payload') == 'cGVyc29u' for m in owner_ws.sent))
        self.assertEqual(owner_ws.sent[-1]['streamSid'], 'MZ9')
        # The owner, to the person.
        owner_ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': 'b3duZXI='}})
        await until(lambda: any(m.get('event') == 'media' and m['media']['payload'] == 'b3duZXI='
                                for m in ws.sent))
        # They hang up: the voice comes back to see the person off.
        owner_ws.push({'event': 'stop'})
        await asyncio.wait_for(owner_task, 3)
        await until(lambda: len(FakeLive.instances) == 2 and not session.asleep)
        self.assertIn('took over this call',
                      FakeLive.instances[-1].config['input'][-1]['content'][0]['text'])
        self.assertIn({'speaker': 'note', 'text': 'Robin left the call.'}, session.ctx.transcript)
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertGreaterEqual(done['usage']['ownerTalkedSeconds'], 1)
        # The summary is told that Robin took over, since that talk is not in the transcript.
        from test_phone import FakeSummarizer
        self.assertTrue(any(fact.startswith('Robin took over the call and talked with them directly')
                            for fact in FakeSummarizer.facts), FakeSummarizer.facts)

    async def test_the_person_hanging_up_while_the_owner_talks_ends_it_quietly(self):
        class RealisticSocket(FakeTwilioSocket):
            async def close(self, **kwargs):
                await super().close(**kwargs)
                await asyncio.sleep(0.05)  # a real socket's close takes a moment: others run

        record, session, ws, live, task = await self.call()
        await self.h.service.transfer(record['id'], owner='local')
        self.h.line.owner_answer(record['id'], {'Digits': '1'}, PUBLIC)
        owner_ws = RealisticSocket()
        owner_task = asyncio.create_task(session.run_owner_leg(owner_ws, {'streamSid': 'MZ9'}))
        await until(lambda: session._owner_on_line() and session.live is None)
        ws.push({'event': 'stop'})  # the person hangs up
        await asyncio.wait_for(task, 3)
        await asyncio.wait_for(owner_task, 3)
        self.assertTrue(owner_ws.closed)
        self.assertEqual(self.events(record, 'call.owner_left'), [])
        self.assertNotIn({'speaker': 'note', 'text': 'Robin left the call.'}, session.ctx.transcript)
        self.assertEqual(len(FakeLive.instances), 1)  # no voice woken to see them off
        self.assertEqual(session.owner_leg['state'], 'done')

    async def test_any_other_key_and_the_voice_carries_on(self):
        record, session, ws, live, task = await self.call()
        await self.h.service.transfer(record['id'], owner='local')
        twiml = self.h.line.owner_answer(record['id'], {'Digits': '2'}, PUBLIC)
        self.assertIn(OWNER_DECLINED, twiml)
        self.assertNotIn('<Stream', twiml)
        await until(lambda: self.events(record, 'call.owner_unavailable'))
        self.assertEqual(self.events(record, 'call.owner_unavailable'), [{'reason': 'declined'}])
        await until(lambda: any("can't come to the phone" in text for _kind, text in live.appends))
        self.assertIsNone(self.h.line.claim_owner(record['id'], session.owner_token))
        # Their phone not answering, as the provider reports it, is the same.
        await self.h.service.transfer(record['id'], owner='local')
        self.h.line.on_owner_status(record['id'], {'CallStatus': 'no-answer'})
        await until(lambda: len(self.events(record, 'call.owner_unavailable')) == 2)
        self.assertEqual(self.events(record, 'call.owner_unavailable')[1], {'reason': 'no_answer'})
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)

    async def test_connect_owner_needs_their_phone(self):
        del self.h.env['SMITLINE_OWNER_PHONE']
        with self.assertRaises(CallError) as caught:
            await self.h.service.create(brief(connectOwner=True))
        self.assertEqual(caught.exception.code, 'owner_phone_missing')


class RecordTests(unittest.TestCase):
    def test_the_summary_hears_about_the_hold_and_the_owner(self):
        from call_result import phone_facts
        self.assertEqual(phone_facts({}, 'Robin'), [])
        self.assertEqual(phone_facts({'holdSeconds': 20}, 'Robin'), [])
        self.assertEqual(phone_facts({'holdSeconds': 1500, 'ownerTalkedSeconds': 44}, 'Robin'), [
            'The call waited on hold for about 25 minutes in all.',
            'Robin took over the call and talked with them directly for about 44 seconds. '
            'That conversation is not in the transcript.'])
        self.assertEqual(phone_facts({'holdSeconds': 70}, ''), [
            'The call waited on hold for about 1 minute in all.'])

    def test_the_owners_phone_is_a_second_call_in_the_cost(self):
        record = {'channel': 'phone', 'status': 'completed',
                  'usage': {'phoneSeconds': 120, 'phoneProvider': 'twilio', 'ownerLegSeconds': 90}}
        phone = next(item for item in call_cost(record, {})['items'] if item['kind'] == 'phone')
        self.assertEqual(phone['ownerLegSeconds'], 90)
        self.assertEqual(phone['amount'], 0.056)  # 2 + 2 started minutes at $0.014

    def test_notes_are_marked_and_a_hold_nobody_answered_needs_no_summary(self):
        entries = [{'speaker': 'other', 'text': 'Please hold.'},
                   {'speaker': 'note', 'text': 'On hold.'},
                   {'speaker': 'note', 'text': 'Nobody picked up after about an hour on hold; Smitline hung up.'}]
        self.assertIn('Note: On hold.', transcript_text(entries))
        result = result_without_conversation('hold_timeout', transcript=entries)
        self.assertEqual(result['outcome'], 'not_reached')
        self.assertEqual(result['summary'], entries[-1]['text'])
        # Once the assistant talked with someone, the summary model judges it.
        talked = entries + [{'speaker': 'agent', 'text': 'Hi, I am calling about a bill.'}]
        self.assertIsNone(result_without_conversation('hold_timeout', transcript=talked))


if __name__ == '__main__':
    unittest.main()
