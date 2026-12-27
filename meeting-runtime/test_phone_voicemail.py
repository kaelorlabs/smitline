"""Calls that leave no message on a voicemail (leaveVoicemail: false): it is hung up on in silence,
and a person, a call screener or a phone menu never is."""
import asyncio
import base64
import json
import tempfile
import unittest
import unittest.mock

from barge_in import frame_level_db
from call_brief import CallBrief
from call_result import (
    NO_MESSAGE, NO_MESSAGE_NOTE, fallback_result, result_without_conversation, without_a_message,
)
from hold_judge import VOICEMAIL_QUESTION
from phone_line import SILENT_FRAME_DB
from phone_prompts import (
    END_CALL_TOOL, backend_instructions, delegation_config, machine_hint, opening_cue,
    voice_instructions,
)
from test_phone import (
    SIP_ENV, FakeLive, FakeSideband, FakeSipClient, FakeSummarizer, PhoneHarness, brief, until,
)

GREETING = "Hi, you've reached Dana. Please leave a message after the tone."


def parsed(**overrides):
    return CallBrief.from_dict(brief(**overrides))


class BriefTests(unittest.TestCase):
    def test_a_message_is_left_unless_the_brief_says_not_to(self):
        for on in (parsed(), parsed(leaveVoicemail=True), parsed(leaveVoicemail=None)):
            self.assertTrue(on.leave_voicemail)
            self.assertNotIn('leaveVoicemail', on.to_dict())
        off = parsed(leaveVoicemail=False)
        self.assertFalse(off.leave_voicemail)
        self.assertIs(off.to_dict()['leaveVoicemail'], False)
        self.assertEqual(CallBrief.from_dict(off.to_dict()), off)

    def test_fails_closed(self):
        with self.assertRaisesRegex(ValueError, 'leaveVoicemail'):
            parsed(leaveVoicemail='no')
        meeting = {'channel': 'meeting', 'to': 'https://zoom.us/j/123456789', 'onBehalfOf': 'Robin',
                   'objective': 'Take notes'}
        self.assertTrue(CallBrief.from_dict(meeting).leave_voicemail)
        with self.assertRaisesRegex(ValueError, 'only for phone calls'):
            CallBrief.from_dict({**meeting, 'leaveVoicemail': False})


class PromptTests(unittest.TestCase):
    def reasons(self, brief_):
        tool = delegation_config(brief_)['responses']['tools'][0]
        return tool['parameters']['properties']['reason']['enum'], tool['description']

    def test_by_default_nothing_changes(self):
        self.assertIn('wait for the beep, then leave a short message', voice_instructions(parsed()))
        self.assertIs(delegation_config(parsed())['responses']['tools'][0], END_CALL_TOOL)
        self.assertNotIn('Say nothing to a voicemail', opening_cue(parsed()))

    def test_turned_off_no_prompt_asks_for_a_message(self):
        for phone in (None, '+14155550142'):
            off = parsed(leaveVoicemail=False)
            told = voice_instructions(off, calling_owner=bool(phone))
            self.assertIn('Voicemail: leave no message on this call.', told)
            self.assertIn('is not a voicemail, nor is a person', told)
            for text in (told, backend_instructions(off), machine_hint(off), opening_cue(off)):
                self.assertNotIn('leave a short message', text)
                self.assertNotIn('voicemail_left', text)
        self.assertIn('a voicemail answered, which gets no message', backend_instructions(off))
        self.assertIn('Say nothing to a voicemail.', opening_cue(off))
        reasons, description = self.reasons(off)
        self.assertIn('voicemail', reasons)
        self.assertNotIn('voicemail_left', reasons)
        self.assertNotIn('voicemail_left', description)
        self.assertIn('voicemail_left', END_CALL_TOOL['parameters']['properties']['reason']['enum'])

    def test_the_question_covers_what_is_not_a_voicemail(self):
        self.assertEqual([choice['value'] for choice in VOICEMAIL_QUESTION['choices']],
                         ['voicemail', 'screener', 'menu', 'person', 'unclear'])


class ResultTests(unittest.TestCase):
    def test_only_the_note_and_nothing_said_need_no_summary(self):
        other = {'speaker': 'other', 'text': GREETING}
        note = {'speaker': 'note', 'text': NO_MESSAGE_NOTE}
        result = result_without_conversation('voicemail', transcript=[other, note])
        self.assertEqual((result['outcome'], result['summary']), ('voicemail', NO_MESSAGE))
        self.assertEqual([line['text'] for line in result['transcript']], [GREETING, NO_MESSAGE_NOTE])
        # Someone was talked with first, or a message may be on the recording: that needs a summary.
        said = {'speaker': 'agent', 'text': 'Hi, is Dana there?'}
        for entries in ([said, said, other, note], [other, said], [other]):
            self.assertIsNone(result_without_conversation('voicemail', transcript=entries))
        self.assertIsNone(result_without_conversation('hangup', transcript=[other, note]))
        # A hello that the greeting cut off is not talking with anyone.
        began = {'speaker': 'agent', 'text': 'Hi,'}
        cut = result_without_conversation('voicemail', transcript=[began, other, note])
        self.assertEqual(cut['summary'], NO_MESSAGE)

    def test_a_summary_always_says_that_no_message_was_left(self):
        for summary, shown in (('A screener asked who was calling.',
                                f'{NO_MESSAGE} A screener asked who was calling.'),
                               ('Reached voicemail and No message was left.', 'Reached voicemail and No message was left.')):
            result = without_a_message({'outcome': 'not_reached', 'summary': summary})
            self.assertEqual(result, {'outcome': 'voicemail', 'summary': shown})
        note = {'speaker': 'note', 'text': NO_MESSAGE_NOTE}
        self.assertTrue(fallback_result('voicemail', [note], 9, 'timeout')['summary'].startswith(NO_MESSAGE))
        self.assertFalse(fallback_result('voicemail', [], 9, 'timeout')['summary'].startswith(NO_MESSAGE))


class NoMessageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        FakeSummarizer.calls = 0
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        self.h.twilio.flavor = 'signalwire'
        self.quiet = unittest.mock.patch.multiple('phone_hold', JUDGE_QUIET=0.02, PERSON_QUIET=0.01)
        self.quiet.start()

    async def asyncTearDown(self):
        self.quiet.stop()
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self, **overrides):
        record, session = await self.h.dial(**{'leaveVoicemail': False, **overrides})
        ws, live, task = await self.h.connect(record, session)
        live.push({'type': 'session.started', 'session': {}})
        return record, session, ws, live, task

    def hears(self, live, words, voicemail, kind='other'):
        """The line says something; what the judge makes of it."""
        self.h.judge.kinds.append(kind)
        self.h.judge.voicemails.append(voicemail)
        live.push({'type': 'session.input_transcript.delta', 'delta': words})

    def says(self, live, words, seconds=0.2):
        live.push({'type': 'session.output_transcript.delta', 'delta': words})
        live.push({'type': 'session.output_audio.delta',
                   'delta': base64.b64encode(b'\x2a' * int(8000 * seconds)).decode()})

    def end_call(self, live, reason='voicemail'):
        live.push({'type': 'response.event', 'delegation_id': 'd1', 'event': {
            'type': 'response.output_item.done', 'item': {
                'type': 'function_call', 'call_id': 'fc1', 'name': 'end_call',
                'arguments': json.dumps({'reason': reason})}}})

    def played(self, ws):
        return sum(1 for m in ws.sent if m['event'] == 'media'
                   and frame_level_db(base64.b64decode(m['media']['payload'])) >= SILENT_FRAME_DB)

    def events(self, record, kind):
        return [e['data'] for e in self.h.service.events(record['id']) if e['type'] == kind]

    async def hung_up_without_a_word(self, record, ws, live, task, last_line=True):
        await until(lambda: ws.closed, 5)
        await asyncio.wait_for(task, 3)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(self.played(ws), 0)
        self.assertEqual(self.events(record, 'call.voicemail_hangup'), [{'reason': 'no_message'}])
        self.assertEqual((done['endReason'], done['result']['outcome'], done['result']['summary']),
                         ('voicemail', 'voicemail', NO_MESSAGE))
        self.assertIsNone(done['result']['disclosureVerified'])
        note = {'speaker': 'note', 'text': NO_MESSAGE_NOTE}
        self.assertIn(note, done['result']['transcript'][-1:] if last_line else done['result']['transcript'])
        self.assertEqual(FakeSummarizer.calls, 0)
        self.assertFalse([text for _kind, text in live.appends if 'has not said' in str(text)])
        self.assertIn(('CA123', {'status': 'completed'}), self.h.twilio.updates)
        return done

    async def goes_on(self, record, session, ws, task, seconds=0.5):
        await asyncio.sleep(seconds)
        self.assertFalse(ws.closed)
        self.assertFalse(session._hanging_up)
        self.assertFalse(session.at_menu)
        self.assertFalse(session._maybe_voicemail)
        self.assertEqual(self.events(record, 'call.voicemail_hangup'), [])
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 5)

    async def test_a_voicemail_is_hung_up_on_and_hears_nothing(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, GREETING, ('voicemail', 0.99))
        self.says(live, "Hi, I'm calling on behalf of Robin about Friday's booking.", seconds=2)
        await self.hung_up_without_a_word(record, ws, live, task)

    async def test_a_hello_the_greeting_cut_off_changes_nothing(self):
        record, session, ws, live, task = await self.call()
        live.push({'type': 'session.output_transcript.delta', 'delta': 'Hi,'})
        self.hears(live, GREETING, ('voicemail', 0.99))
        await until(lambda: session._hanging_up)
        live.push({'type': 'error', 'error': {'code': 'context_injection_incomplete'}})
        live.push({'type': 'session.output_transcript.delta', 'delta': 'Okay, hanging up.'})
        await self.hung_up_without_a_word(record, ws, live, task, last_line=False)
        self.assertEqual(self.events(record, 'call.voice_error'), [])
        judged = self.events(record, 'call.line_judged')[-1]
        self.assertEqual((judged['voicemail'], judged['voicemailConfidence']), ('voicemail', 0.99))

    async def test_in_any_language(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, 'Bonjour, vous êtes bien chez Dana. Laissez-moi un message après le bip.',
                   ('voicemail', 0.98))
        await self.hung_up_without_a_word(record, ws, live, task)

    async def test_the_end_of_a_greeting_is_judged_with_the_rest_of_it(self):
        # Its words are written down in pieces, the last ones once the line is quiet again.
        record, session, ws, live, task = await self.call()
        self.hears(live, "It's Dana. Leave me a message", ('voicemail', 0.6))
        await until(lambda: len(self.h.judge.asked) == 1)
        await asyncio.sleep(0.1)
        self.assertFalse(session._hanging_up)
        self.hears(live, " and I'll call you back.", ('voicemail', 0.95))
        await self.hung_up_without_a_word(record, ws, live, task)
        self.assertEqual(self.h.judge.asked[1], "It's Dana. Leave me a message and I'll call you back.")

    async def test_who_begins_to_talk_after_the_greeting_is_judged_alone(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, "It's Dana. Leave me a message.", ('voicemail', 0.6))
        await until(lambda: len(self.h.judge.asked) == 1)
        await asyncio.sleep(0.1)
        session._line_began += 5  # the line was quiet, and then someone talked
        self.hears(live, " What's this about?", ('person', 0.8), 'person')
        await until(lambda: len(self.h.judge.asked) == 2)
        self.assertEqual(self.h.judge.asked[1], "What's this about?")
        self.assertEqual(self.h.judge.earlier[1][-1], ('other', "It's Dana. Leave me a message."))
        await self.goes_on(record, session, ws, task)

    async def test_the_tone_is_waited_out_but_does_not_keep_the_call(self):
        with unittest.mock.patch('phone_voicemail.PICKUP_SECONDS', 0.6):
            record, session, ws, live, task = await self.call()
            session.detector.speaking = True
            self.hears(live, GREETING, ('voicemail', 0.99))
            await until(lambda: session._maybe_voicemail)
            await asyncio.sleep(0.3)
            self.assertFalse(ws.closed)
            await self.hung_up_without_a_word(record, ws, live, task)

    async def test_who_picks_up_during_the_greeting_is_answered(self):
        with unittest.mock.patch('phone_voicemail.PICKUP_SECONDS', 0.6):
            record, session, ws, live, task = await self.call()
            session.detector.speaking = True  # something sounds on the line after the greeting
            self.hears(live, GREETING, ('voicemail', 0.99))
            await until(lambda: len(self.h.judge.asked) == 1)
            await asyncio.sleep(0.2)
            self.hears(live, " Hello? Sorry, I'm here.", ('person', 0.9), 'person')
            session.detector.speaking = False
            self.says(live, "Hi, I'm calling on behalf of Robin. I'm Robin's AI assistant.")
            await until(lambda: self.played(ws))
            await self.goes_on(record, session, ws, task)

    async def test_a_person_who_talks_of_messages_and_tones_is_not_hung_up_on(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, "Wait for me to talk after the beep, just kidding. It's Dana, who's this?",
                   ('person', 0.9), 'person')
        await until(lambda: session._maybe_voicemail)
        self.says(live, "Hi, I'm calling on behalf of Robin. I'm Robin's AI assistant.")
        await until(lambda: self.played(ws))  # said while it was being told apart, and heard
        await self.goes_on(record, session, ws, task)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertIn("I'm Robin's AI assistant", json.dumps(done['result']['transcript']))

    async def test_a_screener_is_answered_and_its_voicemail_is_not(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, 'Please say your name after the tone.', ('screener', 0.9))
        await until(lambda: session._maybe_voicemail)
        self.says(live, "Hi, I'm calling on behalf of Robin about Friday's booking. I'm Robin's AI assistant.")
        await until(lambda: self.played(ws))
        self.assertFalse(session._maybe_voicemail)
        self.hears(live, 'Thanks. Please stay on the line.', ('screener', 0.8))
        await asyncio.sleep(0.4)
        self.assertFalse(ws.closed)
        self.hears(live, 'This person is not available. Please leave a message after the tone.',
                   ('voicemail', 0.95))
        await until(lambda: ws.closed, 5)
        await asyncio.wait_for(task, 3)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(self.events(record, 'call.voicemail_hangup'), [{'reason': 'no_message'}])
        # What the screener was told is in the transcript, so the summary is written from it.
        self.assertEqual((done['endReason'], done['result']['outcome']), ('voicemail', 'voicemail'))
        self.assertTrue(done['result']['summary'].startswith(NO_MESSAGE))
        self.assertEqual(FakeSummarizer.calls, 1)

    async def test_a_menu_that_takes_messages_is_worked_as_usual(self):
        self.h.guide.steps = [{'action': 'press', 'keys': '2'}]
        record, session, ws, live, task = await self.call()
        self.hears(live, 'For repairs, press 2. To leave a message at the tone, press 3.',
                   ('menu', 0.9), 'menu')
        await until(lambda: self.events(record, 'call.keys_pressed'), 4)
        self.assertEqual(self.events(record, 'call.keys_pressed'), [{'keys': '2'}])
        self.assertFalse(session._maybe_voicemail)
        self.assertFalse(ws.closed)
        # And the voicemail it leads to is hung up on.
        self.hears(live, 'Nobody can take your call. Leave a message after the tone.',
                   ('voicemail', 0.99))
        await self.hung_up_without_a_word(record, ws, live, task)

    async def test_the_menus_guide_ends_it_too_unless_it_is_surely_something_else(self):
        self.h.guide.steps = [{'action': 'voicemail'}, {'action': 'voicemail'}]
        record, session, ws, live, task = await self.call()
        self.hears(live, 'You have reached the workshop, can we take a message?', ('person', 0.9), 'menu')
        await until(lambda: self.events(record, 'call.menu_step'))
        await asyncio.sleep(0.3)
        self.assertFalse(ws.closed or session._hanging_up or session.at_menu)
        self.hears(live, 'You have reached the workshop, leave us a word.', ('unclear', 0.5), 'menu')
        await self.hung_up_without_a_word(record, ws, live, task)

    async def test_an_unsure_answer_keeps_the_call(self):
        record, session, ws, live, task = await self.call()
        for kind, answer in (('other', ('voicemail', 0.6)), (('person', 0.4), ('voicemail', 0.99)),
                             ('hold', ('voicemail', 0.99))):
            asked = len(self.h.judge.asked)
            self.hears(live, GREETING, answer, kind)
            await until(lambda: len(self.h.judge.asked) > asked)
            await asyncio.sleep(0.2)
            self.assertFalse(ws.closed or session._hanging_up)
        self.assertEqual(self.events(record, 'call.voicemail_hangup'), [])
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 5)

    async def test_the_voices_backend_ends_it_but_not_on_a_person(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, 'Dana here, can I take a message?', ('person', 0.9), 'person')
        await until(lambda: session._not_one)
        self.end_call(live)
        await until(lambda: live.outputs)
        told = json.loads(live.outputs[0][1])
        self.assertIs(told['ok'], False)
        self.assertIn('not a voicemail but a person', told['error'])
        self.assertEqual(self.events(record, 'call.voicemail_end_refused'), [{'line': 'person'}])
        self.assertFalse(ws.closed)
        self.hears(live, 'You have reached Dana.', ('unclear', 0.5))  # put through to it
        await until(lambda: session._not_one is None)
        self.end_call(live)
        await self.hung_up_without_a_word(record, ws, live, task)

    async def test_with_no_judge_the_words_decide(self):
        self.h.env['SMITLINE_HOLD_JUDGE_MODEL'] = 'off'
        with unittest.mock.patch('phone_voicemail.UNJUDGED_QUIET', 0.5):
            record, session, ws, live, task = await self.call()
            live.push({'type': 'session.input_transcript.delta', 'delta': GREETING})
            await self.hung_up_without_a_word(record, ws, live, task)

    async def test_with_no_judge_a_screener_still_hears_the_voice(self):
        self.h.env['SMITLINE_HOLD_JUDGE_MODEL'] = 'off'
        with unittest.mock.patch('phone_voicemail.UNJUDGED_QUIET', 0.5):
            record, session, ws, live, task = await self.call()
            live.push({'type': 'session.input_transcript.delta',
                       'delta': 'Please say your name after the tone.'})
            await until(lambda: session._maybe_voicemail)
            self.says(live, "Robin's AI assistant.")
            await until(lambda: self.played(ws))
            await self.goes_on(record, session, ws, task, seconds=0.8)

    async def test_when_the_judge_cannot_be_reached_the_words_decide(self):
        with unittest.mock.patch('phone_voicemail.UNJUDGED_QUIET', 0.5):
            record, session, ws, live, task = await self.call()
            self.hears(live, GREETING, (None, 0.0), (None, 0.0))
            await self.hung_up_without_a_word(record, ws, live, task)

    async def test_by_default_the_judge_is_not_asked_and_a_message_is_left(self):
        with unittest.mock.patch('phone_line.VOICEMAIL_QUIET_SECONDS', 0.5):
            record, session, ws, live, task = await self.call(leaveVoicemail=None)
            live.push({'type': 'session.input_transcript.delta', 'delta': GREETING})
            await until(lambda: session.voicemail_heard)
            await until(lambda: self.h.judge.asked)
            self.assertEqual(self.h.judge.also, {})
            self.says(live, "Hi, it's Robin's AI assistant, calling about Friday.")
            await until(lambda: ws.closed, 5)
            await asyncio.wait_for(task, 3)
        self.assertGreater(self.played(ws), 0)
        self.assertEqual(self.events(record, 'call.voicemail_hangup'),
                         [{'reason': 'message_left', 'disclosed': True}])


class SipTests(unittest.IsolatedAsyncioTestCase):
    """Over SIP the call's sound does not pass through Smitline: nothing is judged or held back."""

    async def asyncSetUp(self):
        FakeSideband.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name, env=dict(SIP_ENV))
        self.h.line.sip_client_factory = lambda key: FakeSipClient()
        self.h.line.sideband_factory = FakeSideband

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def test_the_words_of_the_greeting_end_it(self):
        with unittest.mock.patch('phone_voicemail.UNJUDGED_QUIET', 0.3):
            record = await self.h.service.create(brief(leaveVoicemail=False))
            await until(lambda: FakeSideband.instances)
            side = FakeSideband.instances[-1]
            side.push({'type': 'transport.answered', 'event_id': 'e2'})
            await until(lambda: self.h.store.get(record['id'])['status'] == 'in_progress')
            side.push({'type': 'session.input_transcript.delta', 'delta': GREETING})
            done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual((done['endReason'], done['result']['summary']), ('voicemail', NO_MESSAGE))


if __name__ == '__main__':
    unittest.main()
