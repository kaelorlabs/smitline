"""A call ends once both sides have said goodbye, in any language (phone_goodbye.py)."""
import asyncio
import json
import time
import unittest
from unittest import mock

from hold_judge import OVER_QUESTION, HoldJudge
from phone_goodbye import Turns
from phone_reply import answer_cue
from test_barge_in import QUIET, SPEECH
from test_phone import until
import test_phone_reply


class GoodbyeTests(test_phone_reply.ReplyTests):
    """On a call past its opening, with a judge that says how sure it is that the call is over."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.quick = [mock.patch(name, value) for name, value in (
            ('phone_goodbye.GOODBYE_POLL', 0.02), ('phone_goodbye.OVER_ASK_SECONDS', 0.1),
            ('phone_goodbye.GOODBYE_QUIET_SECONDS', 0.25), ('phone_goodbye.OVER_LATE_SECONDS', 0.7),
            ('phone_line.GOODBYE_HEARD_SECONDS', 0.05))]
        for patch in self.quick:
            patch.start()

    async def asyncTearDown(self):
        for patch in self.quick:
            patch.stop()
        await super().asyncTearDown()

    # The voice service stamps words with the call's own clock; here a second passes between turns.
    stamp = 0

    def words(self, side, text):
        self.stamp += 1500
        self.live.push({'type': f'session.{side}_transcript.delta', 'delta': text,
                        'start_ms': self.stamp, 'end_ms': self.stamp + 400})

    def hears(self, text, kind='person'):
        self.h.judge.kinds.append(kind)
        self.words('input', text)

    def says(self, text=None, **audio):
        super().says(**audio)
        if text:
            self.words('output', text)

    def hung_up(self):
        return len(self.events('call.goodbye_hangup'))

    async def farewell(self, ours='Merci, bonne journée !', theirs='Merci, au revoir.', over=0.9):
        """A conversation, then goodbyes, with the judge `over` sure that the call is over."""
        await self.call()
        self.hears('Oui, jusqu\'à onze heures.')
        self.says('Parfait.')
        await asyncio.sleep(0.05)
        self.h.judge.over = over
        self.says(ours)
        if theirs:
            await asyncio.sleep(0.12)
            self.hears(theirs)

    async def test_goodbyes_in_any_language_end_the_call(self):
        # A simulated cafe, 2026-12-26: "Merci, au revoir" both ways, then 25 seconds of nothing.
        await self.farewell()
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 1)
        self.assertEqual(self.cues(), [])  # and nobody asks whether they are still there
        said = self.h.judge.overs[-1]
        self.assertEqual(said[-1], ('other', 'Merci, au revoir.'))
        self.assertIn('bonne journée', said[-2][1])
        await self.end()

    async def test_goodbyes_said_at_the_same_time_are_whole(self):
        # A simulated cafe, 2026-12-26: in pieces, the call stayed open for 15 seconds.
        await self.farewell(ours='Thanks so much. Have a good one.', theirs=None, over=None)
        await asyncio.sleep(0.12)
        for speaker, words, start in (('input', 'Bye', 9000), ('output', 'Bye-b', 9100),
                                      ('input', ' now', 9300), ('output', 'ye.', 9400)):
            self.live.push({'type': f'session.{speaker}_transcript.delta', 'delta': words,
                            'start_ms': start, 'end_ms': start + 150})
        await asyncio.sleep(0.6)
        self.assertEqual(self.h.judge.overs[-1][-2:], [('agent', 'Bye-bye.'), ('other', 'Bye now')])
        self.assertEqual(self.hung_up(), 1)  # by the list, too: this judge cannot tell
        await self.end()

    async def test_our_goodbye_with_no_answer_ends_it_too(self):
        await self.farewell(theirs=None)
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 1)
        await self.end()

    async def test_a_call_that_is_only_probably_over_ends_later(self):
        await self.farewell(over=0.4)
        await asyncio.sleep(0.5)
        self.assertEqual(self.hung_up(), 0)
        self.assertEqual(self.cues(), [])
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 1)
        await self.end()

    async def test_one_more_thing_carries_the_call_on(self):
        await self.farewell(ours='Thank you, goodbye.', theirs=None,
                            over=lambda said: 0.0 if 'one more thing' in said[-1][1] else 0.9)
        await asyncio.sleep(0.2)
        self.hears('Wait, one more thing.')
        await asyncio.sleep(0.35)
        self.assertEqual(self.hung_up(), 0)
        self.assertTrue(self.h.judge.overs)
        await asyncio.sleep(0.4)
        self.assertEqual(self.hung_up(), 0)
        self.assertEqual(len(self.cues()), 1)  # it is a turn like any other: it gets an answer
        await self.end()

    async def test_talking_during_the_quiet_keeps_the_call(self):
        await self.farewell(over=0.4)
        await asyncio.sleep(0.45)
        self.line([SPEECH] * 8)  # they talk, and no words of it have come yet
        await asyncio.sleep(0.4)
        self.assertEqual(self.hung_up(), 0)
        self.line([QUIET] * 30)
        await self.end()

    async def test_taking_care_of_something_is_not_a_goodbye(self):
        # The list of English goodbyes takes "I'll take care of it" for one.
        await self.farewell(ours="Okay, I'll take care of it.", theirs=None, over=-0.9)
        await asyncio.sleep(0.9)
        self.assertEqual(self.hung_up(), 0)
        await self.end()

    async def test_the_list_counts_when_the_judge_is_not_sure(self):
        await self.farewell(ours='Thanks for the heads up. Take care.', theirs=None, over=-0.4)
        await asyncio.sleep(0.5)
        self.assertEqual(self.hung_up(), 0)
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 1)
        await self.end()

    async def test_each_thing_said_is_asked_about_once(self):
        await self.farewell(ours='Et demain ?', theirs=None, over=0.0)
        await asyncio.sleep(0.6)
        self.assertEqual(len(self.h.judge.overs), 1)
        await self.end()

    async def test_the_list_decides_when_the_judge_cannot(self):
        await self.farewell(ours='Thanks so much. Goodbye!', theirs='Bye now.', over=None)
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 1)
        await self.end()

    async def test_the_list_decides_when_the_judge_is_too_slow(self):
        await self.farewell(ours='Thanks so much. Goodbye!', theirs='Bye now.', over=None)
        self.h.judge.is_over = lambda said: asyncio.sleep(30)
        await asyncio.sleep(0.45)
        self.assertEqual(self.hung_up(), 0)
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 1)
        await self.end()

    async def test_not_while_the_call_waits_for_something_else(self):
        await self.farewell(ours='Je vous le passe.', theirs=None, over=0.9)
        self.session.owner_leg = {'state': 'ringing'}
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 0)
        self.session.owner_leg = None
        await self.end()

    async def agreed_to_the_owner(self):
        """They said yes to the owner coming on, and the owner's phone rings."""
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550199'
        await self.call(connectOwner=True)
        self.hears('Hi, this is Dana speaking.')
        await until(lambda: self.events('call.owner_asked_for'), 3)
        self.says('May I put Robin on the line?')
        await asyncio.sleep(0.05)
        self.hears('Sure, put them on.')
        await until(lambda: self.events('call.owner_ringing'), 3)

    async def test_goodbyes_end_the_call_after_the_owner_did_not_come(self):
        await self.agreed_to_the_owner()
        self.h.judge.over = 0.9
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 0)  # it rings: they are waiting for the owner
        self.h.line.on_owner_status(self.record['id'], {'CallStatus': 'no-answer'})
        await until(lambda: self.events('call.owner_unavailable'))
        self.says("Robin can't come to the phone. Thank you, goodbye.")
        await asyncio.sleep(0.12)
        self.hears('Okay, bye.')
        await until(self.hung_up, 2)
        await self.end()

    async def test_waiting_for_the_owner_is_no_slow_reply(self):
        with mock.patch('phone_reply.SLOW_REPLY_SECONDS', 0.3):
            for ends in (False, True):
                await self.agreed_to_the_owner()
                self.hears('Okay, thanks.')
                self.session._they_finished(time.monotonic())
                await asyncio.sleep(0.5)
                if not ends:
                    self.h.line.on_owner_status(self.record['id'], {'CallStatus': 'no-answer'})
                    await until(lambda: self.events('call.owner_unavailable'))
                    self.says("Robin can't come to the phone.")
                    await asyncio.sleep(0.1)
                await self.end()
                self.assertEqual(self.events('call.slow_reply'), [])

    async def test_who_waits_after_the_owner_did_not_come_is_answered(self):
        await self.agreed_to_the_owner()
        self.h.line.on_owner_status(self.record['id'], {'CallStatus': 'no-answer'})
        await until(lambda: self.events('call.owner_unavailable'))
        self.h.judge.over = 0.0
        self.says("Robin can't come to the phone.")
        await asyncio.sleep(0.05)
        before = len(self.cues())
        self.hears('Can you tell me what it is about?')
        await until(lambda: len(self.cues()) > before, 2)
        await self.end()

    async def test_a_call_asked_to_end_hangs_up_after_its_goodbye(self):
        await self.call()
        self.hears("Oui, jusqu'à onze heures.")
        await asyncio.sleep(0.05)
        await self.h.service.end(self.record['id'], owner='local')
        self.h.judge.over = 0.9
        self.says('Merci, au revoir.')
        await asyncio.sleep(0.6)
        self.assertEqual(self.hung_up(), 1)
        await self.end()

    async def test_nobody_is_asked_about_before_they_have_said_a_word(self):
        await self.call()
        self.h.judge.over = 0.9
        await asyncio.sleep(0.5)
        self.assertEqual((self.h.judge.overs, self.hung_up()), ([], 0))
        await self.end()


# The tests of the class it is built on run in test_phone_reply.py.
for _name in dir(test_phone_reply.ReplyTests):
    if _name.startswith('test_') and _name not in vars(GoodbyeTests):
        setattr(GoodbyeTests, _name, None)


class TurnsTests(unittest.TestCase):
    def lines(self, *said):
        turns = Turns()
        for speaker, text, start, end in said:
            turns.add(speaker, text, start, end)
        return turns.lines()

    def test_one_after_the_other(self):
        self.assertEqual(self.lines(('agent', 'Are you', 0, 300), ('agent', ' open?', 300, 600),
                                    ('other', 'Yes.', 1500, 1800), ('agent', 'Great.', 2500, 2900)),
                         [('agent', 'Are you open?'), ('other', 'Yes.'), ('agent', 'Great.')])

    def test_the_end_of_their_sentence_after_our_first_word(self):
        self.assertEqual(self.lines(('other', 'Till eleven', 0, 700), ('agent', 'Great,', 800, 1000),
                                    ('other', ' tonight.', 900, 1200), ('agent', ' thanks.', 1000, 3000)),
                         [('other', 'Till eleven tonight.'), ('agent', 'Great, thanks.')])

    def test_what_they_said_while_we_said_goodbye_is_not_answered_yet(self):
        self.assertEqual(self.lines(('other', 'Bye, wait,', 0, 500), ('agent', 'Bye-b', 200, 400),
                                    ('other', ' what name?', 500, 900), ('agent', 'ye.', 600, 950)),
                         [('agent', 'Bye-bye.'), ('other', 'Bye, wait, what name?')])

    def test_a_quick_answer_comes_after_what_it_answers(self):
        self.assertEqual(self.lines(('agent', 'Anything else?', 0, 1000), ('other', 'For four?', 900, 1500),
                                    ('agent', 'Yes. Bye!', 1600, 2200)),
                         [('agent', 'Anything else?'), ('other', 'For four?'), ('agent', 'Yes. Bye!')])

    def test_goodbyes_on_top_of_each_other_on_a_simulated_call(self):
        # The times GPT-Live gave them, 2026-12-26.
        self.assertEqual(self.lines(('other', " Oui, c'est ça", 20800, 21800), ('other', '. Bonne', 22400, 22600),
                                    ('other', ' journée', 22800, 23000), ('agent', ' Au revoir', 23200, 23400),
                                    ('other', ', bye', 23400, 23600), ('agent', '.', 23400, 23600),
                                    ('other', '.', 23600, 23800)),
                         [('agent', 'Au revoir.'), ('other', "Oui, c'est ça. Bonne journée, bye.")])

    def test_without_times_what_comes_later_was_said_later(self):
        self.assertEqual(self.lines(('other', 'Hello?', None, None), ('agent', 'Hi.', None, None),
                                    ('other', 'Yes?', None, None), ('agent', 'Bye!', None, None)),
                         [('other', 'Hello?'), ('agent', 'Hi.'), ('other', 'Yes?'), ('agent', 'Bye!')])

    def test_a_new_voice_session_starts_its_clock_again(self):
        self.assertEqual(self.lines(('other', 'Hold on.', 60000, 60500), ('agent', 'Sure.', 61000, 61200),
                                    ('other', 'I am back.', 100, 900)),
                         [('other', 'Hold on.'), ('agent', 'Sure.'), ('other', 'I am back.')])


class IsOverTests(unittest.IsolatedAsyncioTestCase):
    def judge(self, choice, confidence):
        self.asked = []

        async def post(payload):
            self.asked.append(payload)
            if choice is None:
                raise RuntimeError('no answer')
            return {'answers': [{'name': 'over', 'choice': choice, 'confidence': confidence}],
                    'usage': {'input_tokens': 210}}
        return HoldJudge('key', post=post)

    async def test_how_sure_it_is(self):
        said = [('agent', 'Merci, au revoir.'), ('other', 'Au revoir.')]
        judge = self.judge('over', 0.8)
        self.assertEqual(await judge.is_over(said), 0.8)
        self.assertEqual(judge.tokens['input'], 210)
        self.assertEqual(self.asked[0]['questions'], [OVER_QUESTION])
        self.assertTrue(self.asked[0]['input'].endswith(
            'Assistant: Merci, au revoir.\nOther side: Au revoir.'))
        self.assertEqual(await self.judge('open', 0.8).is_over(said), -0.8)
        self.assertIsNone(await self.judge(None, 0).is_over(said))
        self.assertIsNone(await self.judge('over', 'very').is_over(said))

    async def test_it_is_asked_about_the_end_of_the_call(self):
        said = [('other', 'Wait, one more thing.'), ('agent', 'Noted. Take care.'), ('other', 'Bye.'),
                ('agent', 'Bye.')]
        await self.judge('over', 0.8).is_over(said)
        self.assertNotIn('one more thing', self.asked[0]['input'])
        self.assertIn('Take care', self.asked[0]['input'])

    def test_the_question_names_no_language(self):
        words = json.dumps(OVER_QUESTION)
        self.assertIn('in any language', words)
        self.assertNotIn('au revoir', words.lower())


if __name__ == '__main__':
    unittest.main()
