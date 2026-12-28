"""How long someone waits for the voice, and the cue when it says nothing (phone_reply.py)."""
import asyncio
import base64
import re
import tempfile
import unittest
from unittest import mock

from call_brief import CallBrief
from hold_judge import TURN_QUESTION, HoldJudge
from phone_line import SILENCE_PROMPT_SECONDS
from phone_prompts import opening_cue, voice_instructions
import phone_reply
from phone_reply import answer_cue
from test_barge_in import QUIET, SPEECH
from test_phone import FakeLive, PhoneHarness, brief, until


class ReplyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        self.patches = [mock.patch('phone_reply.' + name, value) for name, value in
                        (('ANSWER_DUE_SECONDS', 0.4), ('TURN_CHECK_AHEAD', 0.2), ('WORDS_LAG', 0.05),
                         ('ANSWER_POLL', 0.02), ('ANSWER_UNSURE_SECONDS', 0.8),
                         ('STILL_TALKING_SECONDS', 0.8), ('WORDLESS_REPLY_SECONDS', 0.4))]
        self.patches += [mock.patch('phone_hold.JUDGE_QUIET', 0.05)]
        for patch in self.patches:
            patch.start()

    async def asyncTearDown(self):
        for patch in self.patches:
            patch.stop()
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self, **overrides):
        record, session = await self.h.dial(**overrides)
        ws, live, task = await self.h.connect(record, session)
        live.push({'type': 'session.started', 'session': {}})
        session._listened_first = True  # past the opening, where the line has the floor (phone_menu.py)
        self.record, self.session, self.ws, self.live, self.task = record, session, ws, live, task
        self.says("Hi, I'm calling on behalf of Robin about a table. I'm Robin's AI assistant.")
        await asyncio.sleep(0.1)
        return session

    def hears(self, text, kind='person'):
        self.h.judge.kinds.append(kind)
        self.live.push({'type': 'session.input_transcript.delta', 'delta': text})

    def says(self, text=None, *, byte=0x2a, seconds=0.1):
        audio = base64.b64encode(bytes([byte]) * int(8000 * seconds)).decode()
        self.live.push({'type': 'session.output_audio.delta', 'delta': audio})
        if text:
            self.live.push({'type': 'session.output_transcript.delta', 'delta': text})

    def line(self, frames):
        for frame in frames:
            self.ws.push({'event': 'media', 'media': {'track': 'inbound',
                                                      'payload': base64.b64encode(frame).decode()}})

    def cues(self):
        return [text for _kind, text in self.live.appends if text == answer_cue()]

    def voice_writes(self, text):
        """A word of what the voice says next: it comes a moment before the sound of it."""
        self.live.push({'type': 'session.output_transcript.delta', 'delta': text})

    def events(self, kind):
        return [e['data'] for e in self.h.service.events(self.record['id']) if e['type'] == kind]

    async def end(self):
        self.ws.push({'event': 'stop'})
        await asyncio.wait_for(self.task, 3)
        return await self.h.service.wait(self.record['id'], timeout=5, owner='local')

    # The cue

    async def test_a_person_nobody_answers_is_answered_once(self):
        # A cafe, 2026-12-25: "Roger's been here", then 12 seconds of silence, and they hung up.
        await self.call()
        self.hears("Roger's been here")
        await until(self.cues, 2)
        self.assertEqual(self.h.judge.turns, [("Roger's been here", 'agent')])
        await asyncio.sleep(0.8)
        self.assertEqual(len(self.cues()), 1)  # not again for the same words
        self.hears('Hello?')  # one word is enough to be waiting
        await until(lambda: len(self.cues()) == 2, 2)
        done = await self.end()
        self.assertEqual(done['usage']['audio']['repliesCued'], 2)
        self.assertGreaterEqual(self.events('call.reply_cued')[0]['waitedMs'], 400)

    async def test_a_voice_that_answers_is_left_alone(self):
        await self.call()
        self.hears('Yes, how can I help?')
        await asyncio.sleep(0.05)
        self.says('A table for four, please.')
        await asyncio.sleep(0.8)
        self.assertEqual(self.cues(), [])
        self.assertEqual(self.h.judge.turns, [])  # and nothing was asked about it
        done = await self.end()
        self.assertNotIn('repliesCued', done['usage']['audio'])

    async def test_a_voice_that_has_started_is_told_nothing(self):
        # GPT-Live has no event for the start of a turn. The first word of its transcript is the
        # earliest sign, before any sound: a note then would land on a reply that is on its way.
        await self.call()
        self.hears('Could I leave a message instead?')
        await asyncio.sleep(0.1)
        self.voice_writes('Sure,')
        await asyncio.sleep(0.9)
        self.assertEqual(self.cues(), [])
        done = await self.end()
        self.assertNotIn('repliesCued', done['usage']['audio'])

    async def test_a_late_full_stop_is_not_the_start_of_an_answer(self):
        await self.call()
        self.hears('Yes?')
        await asyncio.sleep(0.1)
        self.voice_writes('.')  # of what it said before
        await until(self.cues, 2)
        await self.end()

    async def test_the_note_is_silent_context(self):
        # An appended instruction can interrupt speech in progress (OpenAI's guides), and the voice
        # has answered one out loud. Silent context does neither when the voice starts just then.
        await self.call()
        self.hears('Hello?')
        await until(self.cues, 2)
        kinds = {kind for kind, text in self.live.appends if text == answer_cue()}
        self.assertEqual(kinds, {'session.thinking.append'})
        await self.end()

    async def test_on_a_noisy_line_their_words_say_when_they_stopped(self):
        # Sound that never stops is them talking on only for a while: with no new words it is noise.
        with mock.patch('phone_reply.STILL_TALKING_SECONDS', 0.9), \
                mock.patch('phone_reply.ANSWER_UNSURE_SECONDS', 3.0):
            session = await self.call()
            self.line([QUIET] * 5 + [SPEECH] * 20)
            self.hears('Hello?')
            await asyncio.sleep(0.65)
            self.assertTrue(session.detector.speaking)
            self.assertEqual(self.cues(), [])  # on a quiet line it would have come by now
            await until(self.cues, 2)
            self.assertEqual(self.h.judge.turns, [('Hello?', 'agent')])  # and whose turn was asked
            await self.end()

    async def test_someone_thinking_or_a_recording_is_left_alone(self):
        await self.call()
        for turn in ('them', 'nobody'):
            self.h.judge.whose = turn
            self.hears('Um, let me see')
            await asyncio.sleep(1.0)
        self.assertEqual(len(self.h.judge.turns), 2)
        self.assertEqual(self.cues(), [])
        await self.end()

    async def test_when_nobody_can_tell_the_voice_gets_longer(self):
        await self.call()
        self.h.judge.whose = None
        self.hears('Well now')
        await asyncio.sleep(0.55)
        self.assertEqual(self.cues(), [])
        await until(self.cues, 2)
        await self.end()

    async def test_talking_on_starts_the_wait_again(self):
        await self.call()
        for words in ('We have', ' a table', ' at seven', ' or eight'):
            self.hears(words)
            await asyncio.sleep(0.25)
            self.assertEqual(self.cues(), [])
        await until(self.cues, 2)
        self.assertEqual(self.h.judge.turns[-1][0], 'We have a table at seven or eight')
        await self.end()

    async def test_quiet_is_right_at_menus_holds_voicemails_and_goodbyes(self):
        for words, kind in (('For sales, press 1. For support, press 2.', 'menu'),
                            ('All of our agents are busy. Please stay on the line.', 'hold'),
                            ('Please leave a message after the tone.', 'other')):
            with self.subTest(words):
                await self.call()
                self.hears(words, kind)
                await asyncio.sleep(1.0)
                self.assertEqual(self.cues(), [])
                self.ws.push({'event': 'stop'})
                await asyncio.wait_for(self.task, 3)
                await self.h.service.wait(self.record['id'], timeout=5, owner='local')
        session = await self.call()
        session.owner_leg = {'state': 'ringing'}  # "just a moment, I'm getting Robin": "Thank you"
        self.hears('Thank you')
        await asyncio.sleep(1.0)
        self.assertEqual(self.cues(), [])
        session.owner_leg = None
        self.says('Thank you, goodbye!')
        await asyncio.sleep(0.1)
        self.hears('Bye now')
        await asyncio.sleep(1.0)
        self.assertEqual(self.cues(), [])
        await self.end()

    async def test_who_carries_on_after_the_goodbye_is_answered(self):
        await self.call()
        self.says('Thank you, goodbye!')
        await asyncio.sleep(0.1)
        self.hears('Wait, one more thing: which name was it?')
        await until(self.cues, 2)
        await self.end()

    async def test_people_in_a_meeting_talk_to_each_other(self):
        from dial_in import DialInSession
        self.assertFalse(DialInSession.answers_all)
        session = await self.call()
        session.answers_all = False
        self.hears('Did you see the game?')
        await asyncio.sleep(1.0)
        self.assertEqual(self.cues(), [])
        await self.end()

    # Reply times

    async def test_streamed_silence_is_not_a_reply(self):
        # GPT-Live streams silence between turns, and the first of it counted as the reply: every
        # call said about 500 ms, the one with 12 seconds of silence too.
        await self.call()
        self.line([QUIET] * 5 + [SPEECH] * 20 + [QUIET] * 25)
        self.hears('Yes?')
        for _ in range(8):
            self.says(byte=0xff)
            await asyncio.sleep(0.1)
        self.says('Hello!')
        await asyncio.sleep(0.05)
        delay = (await self.end())['usage']['audio']['replyDelayMs']
        self.assertEqual(delay['count'], 1)
        self.assertGreaterEqual(delay['max'], 1100)  # 0.45 s to notice they stopped, then 0.8 s

    async def test_a_late_reply_and_one_that_never_came_are_told(self):
        with mock.patch('phone_reply.SLOW_REPLY_SECONDS', 0.7), \
                self.assertLogs('smitline.calls', 'WARNING') as logged:
            await self.call()
            self.line([QUIET] * 5 + [SPEECH] * 20 + [QUIET] * 25)
            self.hears('Yes?')
            await asyncio.sleep(0.6)
            self.says('Hello!')
            await asyncio.sleep(0.05)
            self.line([SPEECH] * 20 + [QUIET] * 25)
            self.hears('Who is this?')
            await asyncio.sleep(0.6)
            await self.end()
        slow = self.events('call.slow_reply')
        self.assertEqual([event['answered'] for event in slow], [True, False])
        self.assertTrue(all(event['waitedMs'] >= 700 for event in slow))
        told = '\n'.join(logged.output)
        self.assertEqual(told.count('slow reply'), 2)
        self.assertNotIn('Who is this', told)

    async def test_nothing_is_late_when_they_asked_for_a_moment(self):
        # "Let me connect you. Please hold." and then nothing for 14 s: no reply was due.
        with mock.patch('phone_reply.SLOW_REPLY_SECONDS', 0.7):
            await self.call()
            self.h.judge.whose = 'them'
            self.line([QUIET] * 5 + [SPEECH] * 20 + [QUIET] * 25)
            self.hears('One moment please')
            await asyncio.sleep(1.2)
            self.says('Are you still there?')
            await asyncio.sleep(0.05)
            await self.end()
        self.assertEqual(self.events('call.slow_reply'), [])

    async def test_a_noise_without_words_is_not_a_turn(self):
        # However long the voice is given to answer: words take about a second to arrive.
        with mock.patch('phone_reply.SLOW_REPLY_SECONDS', 0.7), \
                mock.patch('phone_reply.ANSWER_DUE_SECONDS', 3.0):
            await self.call()
            self.line([QUIET] * 5 + [SPEECH] * 20 + [QUIET] * 25)
            await asyncio.sleep(0.8)
            self.says('Hello?')
            await asyncio.sleep(0.05)
            done = await self.end()
        self.assertNotIn('replyDelayMs', done['usage']['audio'])
        self.assertEqual(self.events('call.slow_reply'), [])

    # The transcript

    async def test_what_they_said_is_a_line_before_the_voice_answers(self):
        # An agent following that call saw their words only when the voice spoke again, 12 s later.
        with mock.patch('phone_line.OTHER_LINE_QUIET', 0.05):
            session = await self.call()

            def lines():
                return [entry['text'] for entry in session.ctx.transcript if entry['speaker'] == 'other']
            self.hears("Roger's been here")
            await until(lambda: lines() == ["Roger's been here"], 1)
            self.hears('. Hello?')  # the full stop of the line before comes late
            await until(lambda: lines() == ["Roger's been here", 'Hello?'], 1)
            await self.end()


class OpeningQuestionTests(unittest.TestCase):
    ASKS = 'end the opening with that, as one short question'

    def test_the_opening_ends_with_the_question(self):
        call = CallBrief.from_dict(brief())
        for text in (voice_instructions(call), opening_cue(call)):
            self.assertIn(self.ASKS, text)
            # Still after who, why, and that it is an AI.
            self.assertLess(text.index("I'm Robin's AI assistant"), text.index(self.ASKS))

    def test_not_when_the_question_is_another_one(self):
        owner = CallBrief.from_dict(brief(connectOwner=True))
        call = CallBrief.from_dict(brief())
        for text in (voice_instructions(owner), opening_cue(owner), opening_cue(call, inbound=True),
                     voice_instructions(call, inbound=True), opening_cue(call, calling_owner=True),
                     voice_instructions(call, calling_owner=True)):
            self.assertNotIn(self.ASKS, text)


class AnswerCueTests(unittest.TestCase):
    def test_it_says_that_they_wait_and_not_what_to_say(self):
        # One plain sentence, the same on every call. What to say is the voice's: a note that
        # offered it words was followed by a voice that had an answer of its own.
        cue = answer_cue()
        self.assertEqual(len(re.findall(r'[.!?:;]', cue)), 1)
        self.assertNotIn('"', cue)
        words = set(re.findall(r'[a-z]+', cue.lower()))
        self.assertFalse(words & {'say', 'ask', 'tell', 'answer', 'repeat', 'apologize', 'if', 'or'})

    def test_it_comes_after_any_ordinary_reply_and_before_the_quiet_line_check(self):
        # Left alone the voice starts within 2 or 3 seconds, now and then after 4 or 5.
        self.assertGreaterEqual(phone_reply.ANSWER_DUE_SECONDS, 5.0)
        self.assertLess(phone_reply.TURN_CHECK_AHEAD, 1.0)
        self.assertLessEqual(phone_reply.STILL_TALKING_SECONDS, phone_reply.ANSWER_DUE_SECONDS)
        self.assertGreater(phone_reply.ANSWER_UNSURE_SECONDS, phone_reply.ANSWER_DUE_SECONDS)
        # A voice told at the latest has a few seconds to answer before it is asked whether they
        # are still there (phone_line._watch): the two never come together.
        self.assertGreaterEqual(SILENCE_PROMPT_SECONDS - phone_reply.ANSWER_UNSURE_SECONDS, 3.0)


class WhoseTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_question_and_its_tokens(self):
        asked = []

        async def post(payload):
            asked.append(payload)
            return {'answers': [{'name': 'turn', 'choice': 'them', 'confidence': 0.9}],
                    'usage': {'input_tokens': 290, 'output_tokens': 0}}
        judge = HoldJudge('sk-test', post=post)
        self.assertEqual(await judge.whose_turn([('agent', 'Are you open?')], 'Um'), 'them')
        self.assertEqual(asked[0]['questions'], [TURN_QUESTION])
        self.assertIn('Assistant: Are you open?', asked[0]['input'])
        self.assertEqual(judge.tokens['input'], 290)

    async def test_no_answer_when_it_fails(self):
        async def post(payload):
            raise RuntimeError('down')
        self.assertIsNone(await HoldJudge('sk-test', post=post).whose_turn([], 'Hello?'))


if __name__ == '__main__':
    unittest.main()
