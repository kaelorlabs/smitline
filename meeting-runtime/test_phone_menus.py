"""Phone menus: the voice presses keys ("press 2 for billing") on phone calls, unless the brief
says phoneMenus: false."""
import asyncio
import base64
import json
import math
import tempfile
import time
import unittest
import unittest.mock

import phone_menu
from call_brief import CallBrief
from call_recorder import ULAW
from phone_keys import FREQUENCIES, key_audio, key_payload, menu_keys, shown_keys
from phone_line import SILENT_FRAME_DB
from phone_prompts import (
    PRESS_KEYS_TOOL, backend_instructions, delegation_config, machine_hint, opening_cue,
    voice_instructions,
)
from barge_in import frame_level_db
from test_phone import (
    SIP_ENV, FakeLive, FakeSideband, FakeSipClient, PhoneHarness, brief, until,
)


def press(keys, call_id='fc-keys'):
    return {'type': 'response.event', 'delegation_id': 'dlg-1',
            'event': {'type': 'response.output_item.done',
                      'item': {'type': 'function_call', 'call_id': call_id, 'name': 'press_keys',
                               'arguments': json.dumps({'keys': keys})}}}


def goertzel(samples, frequency, rate=8000):
    k = 2 * math.cos(2 * math.pi * frequency / rate)
    a = b = 0.0
    for sample in samples:
        a, b = sample + k * a - b, a
    return a * a + b * b - k * a * b


def parsed(**overrides):
    return CallBrief.from_dict(brief(**overrides))


class BriefTests(unittest.TestCase):
    def test_on_for_phone_calls_unless_the_brief_turns_it_off(self):
        # Any business may answer with a menu: a call is ready for one without being told.
        self.assertTrue(parsed().phone_menus)
        self.assertNotIn('phoneMenus', parsed().to_dict())
        self.assertTrue(parsed(phoneMenus=True).phone_menus)
        self.assertNotIn('phoneMenus', parsed(phoneMenus=True).to_dict())
        off = parsed(phoneMenus=False)
        self.assertFalse(off.phone_menus)
        self.assertIs(off.to_dict()['phoneMenus'], False)
        for value in (parsed(), off):
            self.assertEqual(CallBrief.from_dict(value.to_dict()), value)
        meeting = CallBrief.from_dict({'channel': 'meeting', 'to': 'https://zoom.us/j/123456789',
                                       'onBehalfOf': 'Robin', 'objective': 'Take notes'})
        self.assertFalse(meeting.phone_menus)
        self.assertNotIn('phoneMenus', meeting.to_dict())

    def test_fails_closed(self):
        with self.assertRaises(ValueError):
            parsed(phoneMenus='yes')
        with self.assertRaisesRegex(ValueError, 'only for phone calls'):
            CallBrief.from_dict({'channel': 'meeting', 'to': 'https://zoom.us/j/123456789',
                                 'onBehalfOf': 'Robin', 'objective': 'Take notes',
                                 'phoneMenus': True})


class PromptTests(unittest.TestCase):
    def tools(self, brief_, **kwargs):
        return [tool['name'] for tool in delegation_config(brief_, **kwargs)['responses']['tools']]

    def test_the_key_tool_comes_only_with_the_brief(self):
        self.assertEqual(self.tools(parsed(phoneMenus=False)), ['end_call', 'record_do_not_call'])
        self.assertEqual(self.tools(parsed()), ['end_call', 'record_do_not_call', 'press_keys'])
        self.assertEqual(self.tools(parsed(phoneMenus=True)),
                         ['end_call', 'record_do_not_call', 'press_keys'])
        self.assertEqual(self.tools(parsed(), inbound=True), ['end_call'])
        self.assertTrue(PRESS_KEYS_TOOL['strict'])

    def test_turned_off_the_voice_gives_up_at_a_menu_as_before(self):
        off = parsed(phoneMenus=False)
        text = voice_instructions(off)
        self.assertIn('automated menu will not let you through. Say that', text)
        self.assertNotIn('Phone menus:', text)
        self.assertNotIn('Phone menus:', backend_instructions(off))
        self.assertNotIn('phone menu', opening_cue(off))
        self.assertIn('a voicemail system or an automated call screener', machine_hint(off))

    def test_with_it_the_voice_works_the_menu(self):
        on = parsed(phoneMenus=True)
        text = voice_instructions(on)
        self.assertIn('Phone menus: an automated phone menu is a recording', text)
        # On a live call the voice handed nothing to its backend until it was told plainly.
        self.assertIn('You cannot press keys yourself', text)
        self.assertIn('only your backend can', text)
        self.assertIn('Say nothing to a menu: do not greet it', text)
        self.assertIn('Never key in a PIN, a password or a card security code', text)
        self.assertIn('still will not let you through after you have tried its options', text)
        backend = backend_instructions(on)
        self.assertIn('call press_keys when the voice assistant asks you', backend)
        self.assertIn('counts as agreeing', backend)
        self.assertIn('do not say hello: listen to its options', opening_cue(on))
        self.assertIn('an automated phone menu', machine_hint(on))


    def test_no_example_keys_steer_the_model(self):
        # Menus differ from call to call: the key comes from what the menu says, and a number from
        # the brief. An example key or number in these texts could be copied instead.
        import re
        on = parsed(phoneMenus=True)
        texts = [PRESS_KEYS_TOOL['description'], backend_instructions(on), voice_instructions(on)]
        for text in texts:
            self.assertFalse(re.search(r'press \d', text), text)
            self.assertEqual(re.findall(r'\d{2,}', text.replace('0-9', '')), [], text)


class KeyTests(unittest.TestCase):
    def test_keys_are_digits_star_hash_and_pauses(self):
        self.assertEqual(menu_keys('2'), '2')
        self.assertEqual(menu_keys(' 408-555 (1212)# '), '4085551212#')
        self.assertEqual(menu_keys('1W2w'), '1w2w')
        for bad in ('', 'ww', '12a', 'A', '1' * 33, 12, None):
            with self.assertRaises(ValueError):
                menu_keys(bad)

    def test_long_entries_show_only_their_length(self):
        self.assertEqual(shown_keys('2'), '2')
        self.assertEqual(shown_keys('1w0#'), '10#')
        self.assertEqual(shown_keys('w4085551212#'), '11 keys')

    def test_each_tone_is_its_two_frequencies(self):
        bands = (697, 770, 852, 941, 1209, 1336, 1477, 1633)
        for key in '0123456789*#':
            audio = key_audio(key)
            self.assertEqual(len(audio), 1600)  # 100 ms of tone, 100 ms of quiet
            samples = [ULAW[byte] for byte in audio[:800]]
            power = {band: goertzel(samples, band) for band in bands}
            self.assertEqual(sorted(sorted(power, key=power.get)[-2:]), list(FREQUENCIES[key]))
            self.assertEqual(set(audio[800:]), {0xFF})


class RelayedKeyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        # The voice's own keys, as on a call Smitline does not work the menus of: no judge, so no
        # check of what its backend asks for (phone_menu._backup_refusal).
        self.h.env['SMITLINE_HOLD_JUDGE_MODEL'] = 'off'

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self, **overrides):
        record, session = await self.h.dial(phoneMenus=True, **overrides)
        ws, live, task = await self.h.connect(record, session)
        live.push({'type': 'session.started', 'session': {}})
        return record, session, ws, live, task

    def events(self, record, kind):
        return [e['data'] for e in self.h.service.events(record['id']) if e['type'] == kind]

    async def test_signalwire_presses_keys_on_the_stream(self):
        self.h.twilio.flavor = 'signalwire'
        record, session, ws, live, task = await self.call()
        live.push(press('1w2'))
        await until(lambda: live.outputs, 4)
        self.assertEqual(live.outputs, [('fc-keys', json.dumps({'ok': True, 'pressed': '12'}))])
        sent = [m for m in ws.sent if m['event'] in ('clear', 'dtmf')]
        self.assertEqual(sent, [{'event': 'clear', 'streamSid': 'MZ1'},
                                {'event': 'dtmf', 'dtmf': {'digit': '1'}, 'streamSid': 'MZ1'},
                                {'event': 'dtmf', 'dtmf': {'digit': '2'}, 'streamSid': 'MZ1'}])
        self.assertEqual(self.events(record, 'call.keys_pressed'), [{'keys': '12'}])
        ws.push({'event': 'stop'})
        await task

    async def test_an_account_number_is_not_kept_in_the_record(self):
        self.h.twilio.flavor = 'signalwire'
        record, session, ws, live, task = await self.call()
        live.push(press('4085551212#'))
        await until(lambda: live.outputs, 6)
        self.assertEqual(json.loads(live.outputs[0][1]), {'ok': True, 'pressed': '11 keys'})
        self.assertEqual(self.events(record, 'call.keys_pressed'), [{'keys': '11 keys'}])
        self.assertNotIn('4085551212', json.dumps(self.h.service.events(record['id'])))
        ws.push({'event': 'stop'})
        await task

    async def test_twilio_plays_the_tones_and_nothing_talks_over_them(self):
        record, session, ws, live, task = await self.call()
        live.push(press('11'))
        await until(lambda: session.keying)
        # The voice starting to talk, and the menu talking on, change nothing while keys play.
        live.push({'type': 'session.output_audio.delta',
                   'delta': base64.b64encode(b'\x2a' * 1600).decode()})
        loud = base64.b64encode(b'\x9a' * 160).decode()
        for _ in range(20):
            ws.push({'event': 'media', 'media': {'track': 'inbound', 'payload': loud}})
        await until(lambda: live.outputs, 6)
        self.assertEqual(json.loads(live.outputs[0][1]), {'ok': True, 'pressed': '11'})
        self.assertEqual([m['event'] for m in ws.sent].count('clear'), 1)
        frames = [base64.b64decode(m['media']['payload']) for m in ws.sent if m['event'] == 'media']
        heard = b''.join(f for f in frames if frame_level_db(f) >= SILENT_FRAME_DB)
        tone = base64.b64decode(key_payload('1'))[:800]
        self.assertEqual(heard, tone + tone)  # two separate presses of 1, and nothing else
        self.assertEqual(self.events(record, 'call.keys_pressed'), [{'keys': '11'}])
        ws.push({'event': 'stop'})
        await task

    async def test_keys_that_are_not_keys_are_refused(self):
        self.h.twilio.flavor = 'signalwire'
        record, session, ws, live, task = await self.call()
        live.push(press('one two'))
        await until(lambda: live.outputs)
        result = json.loads(live.outputs[0][1])
        self.assertFalse(result['ok'])
        self.assertIn('only digits', result['error'])
        self.assertFalse([m for m in ws.sent if m['event'] == 'dtmf'])
        self.assertEqual(self.events(record, 'call.keys_pressed'), [])
        ws.push({'event': 'stop'})
        await task

    async def test_with_phone_menus_off_nothing_is_pressed(self):
        self.h.twilio.flavor = 'signalwire'
        record, session = await self.h.dial(phoneMenus=False)
        ws, live, task = await self.h.connect(record, session)
        live.push({'type': 'session.started', 'session': {}})
        live.push(press('2'))
        live.push({'type': 'session.input_transcript.delta', 'delta': 'Hello?'})
        await until(lambda: session._other_turn)
        self.assertFalse([m for m in ws.sent if m['event'] == 'dtmf'])
        self.assertEqual(live.outputs, [])
        ws.push({'event': 'stop'})
        await task


class SidebandWithSend(FakeSideband):
    def __init__(self, key, session_id):
        super().__init__(key, session_id)
        self.sent = []

    async def send(self, payload):
        self.sent.append(payload)
        return True


class SipKeyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        FakeSideband.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name, env=dict(SIP_ENV))
        self.h.line.sip_client_factory = lambda key: FakeSipClient()
        self.h.line.sideband_factory = SidebandWithSend

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def test_openai_sends_the_keys_on_the_sip_call(self):
        record = await self.h.service.create(brief(phoneMenus=True))
        await until(lambda: FakeSideband.instances)
        side = FakeSideband.instances[-1]
        side.push({'type': 'transport.answered', 'event_id': 'e2'})
        await until(lambda: self.h.store.get(record['id'])['status'] == 'in_progress')
        side.push(press('3#'))
        await until(lambda: side.outputs, 4)
        self.assertEqual(json.loads(side.outputs[0][1]), {'ok': True, 'pressed': '3#'})
        self.assertEqual([p for p in side.sent if p['type'] == 'transport.dtmf.send'],
                         [{'type': 'transport.dtmf.send', 'event': '3'},
                          {'type': 'transport.dtmf.send', 'event': '#'}])


class WorkedMenuTests(unittest.IsolatedAsyncioTestCase):
    """Smitline works the menu itself (phone_menu.py). On 2026-12-22 the voice told a real menu
    "Got it, pressing 1 for English" four times over and never asked for the key."""

    MENU = 'Thank you for calling. For English, press 1. Para español pulse dos.'

    async def asyncSetUp(self):
        FakeLive.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        self.h.twilio.flavor = 'signalwire'
        self.h.guide.people = ('this is Dana.', 'How can I help?', 'Dana speaking.', 'how can I help?')
        self.quiet = unittest.mock.patch.multiple('phone_hold', JUDGE_QUIET=0.02, PERSON_QUIET=0.01)
        self.quiet.start()

    async def asyncTearDown(self):
        self.quiet.stop()
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self, **overrides):
        record, session = await self.h.dial(**overrides)
        ws, live, task = await self.h.connect(record, session)
        live.push({'type': 'session.started', 'session': {}})
        return record, session, ws, live, task

    def events(self, record, kind):
        return [e['data'] for e in self.h.service.events(record['id']) if e['type'] == kind]

    def hears(self, live, words, kind):
        self.h.judge.kinds.append(kind)
        live.push({'type': 'session.input_transcript.delta', 'delta': words})

    def says(self, live, words, seconds=0.2):
        live.push({'type': 'session.output_transcript.delta', 'delta': words})
        live.push({'type': 'session.output_audio.delta',
                   'delta': base64.b64encode(b'\x2a' * int(8000 * seconds)).decode()})

    def played(self, ws):
        return sum(1 for m in ws.sent if m['event'] == 'media'
                   and frame_level_db(base64.b64decode(m['media']['payload'])) >= SILENT_FRAME_DB)

    def keys(self, ws):
        return [m['dtmf']['digit'] for m in ws.sent if m['event'] == 'dtmf']

    def lines(self, session):
        return [(e['speaker'], e['text']) for e in session.ctx.transcript]

    async def end(self, ws, task):
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 5)

    async def test_the_key_is_pressed_though_the_voice_only_says_so(self):
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.at_menu)
        self.says(live, 'Got it, pressing 1 for English.')
        await until(lambda: self.events(record, 'call.keys_pressed'))
        self.assertEqual(self.keys(ws), ['1'])
        self.assertEqual(self.events(record, 'call.keys_pressed'), [{'keys': '1'}])
        self.assertEqual(live.outputs, [])  # nobody asked for it
        await until(lambda: any(kind == 'session.thinking.append' and 'Your system pressed 1' in said
                                for kind, said in live.appends))  # and the voice knows
        self.assertEqual(self.played(ws), 0)  # and the menu heard nothing
        self.assertEqual(self.lines(session), [('other', self.MENU), ('note', 'Pressed 1.')])
        await self.end(ws, task)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['usage']['menuTokens'], {'input': 900, 'cached': 0, 'output': 20})
        self.assertEqual(done['usage']['backendSteps'][0]['tools'], ['menu_press'])

    async def test_the_guide_knows_the_call_and_the_keys_already_pressed(self):
        record, session, ws, live, task = await self.call(objective='Ask about the October bill')
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}, {'action': 'press', 'keys': '2'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.events(record, 'call.keys_pressed'), 4)
        await session.instruct('The account number is 4471.', silent=True)
        self.hears(live, 'For billing, press 2.', 'menu')
        await until(lambda: self.keys(ws) == ['1', '2'], 4)
        instructions, heard = self.h.guide.asked[1]
        self.assertIn('Ask about the October bill', instructions)
        self.assertLess(heard.index('Note: Pressed 1.'), heard.index('For billing, press 2.'))
        self.assertIn('The account number is 4471.', heard)
        await self.end(ws, task)

    async def test_a_person_after_the_menu_hears_the_voices_answer_from_its_start(self):
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        self.h.guide.people = ('Hello?',)
        self.h.judge.kinds.append('person')
        live.push({'type': 'session.input_transcript.delta', 'delta': 'Hello?'})
        self.says(live, "Hi, I'm calling on behalf of Robin.")
        await until(lambda: not session.at_menu)
        await until(lambda: self.played(ws) >= 10, 4)  # all 200 ms of it
        self.assertIn(('agent', "Hi, I'm calling on behalf of Robin."),
                      self.lines(session) + [('agent', session._agent_turn)])
        self.assertEqual([c for k, c in live.appends if 'after the phone menu' in c], [])
        await self.end(ws, task)

    async def test_a_voice_bot_that_passes_for_a_person_is_still_answered_as_a_machine(self):
        # A courier's bot, 2026-12-23: "What specifically can I help you with?" was a person to the
        # judge, the voice chatted with it and read a number out, and the bot misheard it.
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}, {'action': 'say', 'words': 'track a parcel'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        self.hears(live, 'What specifically can I help you with?', ('person', 0.84))
        await until(lambda: any(c.endswith('nothing before or after it: track a parcel')
                                for _k, c in live.appends), 4)
        self.assertTrue(session._machine_on)
        await self.end(ws, task)

    async def test_the_voice_stops_when_the_line_talks_over_its_opening(self):
        # A courier's greeting started while the voice opened; it talked through all of it (2026-12-23).
        record, session, ws, live, task = await self.call()
        self.says(live, "Hi, I'm calling on behalf of Robin.", seconds=4)
        await until(lambda: self.played(ws) >= 2)
        session._listen_first()
        played = self.played(ws)
        self.assertTrue(session.at_menu)
        self.assertEqual(len(self.events(record, 'call.listening_first')), 1)
        await until(lambda: any(m['event'] == 'clear' for m in ws.sent))
        await asyncio.sleep(0.2)
        self.assertLessEqual(self.played(ws), played + 1)  # the rest of the opening is not played
        self.hears(live, self.MENU, 'menu')                # a machine: the menu is worked as ever
        await until(lambda: session._machine_on and self.h.guide.asked)
        session._listen_first()                            # once a call
        self.assertEqual(len(self.events(record, 'call.listening_first')), 1)
        await self.end(ws, task)

    async def opens_again(self, judged):
        with unittest.mock.patch('phone_menu.LISTEN_FIRST_QUIET', 0.1):
            record, session, ws, live, task = await self.call()
            self.says(live, "Hi, I'm calling on behalf of Robin.", seconds=4)
            await until(lambda: self.played(ws) >= 2)
            session._listen_first()
            if judged:
                self.hears(live, 'Hello? Who is this?', judged)
            await until(lambda: any('open again' in c for _k, c in live.appends), 4)
            self.assertFalse(session.at_menu)
            await self.end(ws, task)

    async def test_a_person_who_talked_over_the_opening_hears_it_again(self):
        await self.opens_again(judged='person')

    async def test_the_voice_opens_again_when_nobody_can_tell_what_talked(self):
        await self.opens_again(judged=('other', 0.3))

    async def test_the_voice_opens_again_when_nothing_was_written_down_to_judge(self):
        await self.opens_again(judged=None)

    async def test_a_question_in_two_pieces_is_answered_once(self):
        # "...Please say yes or", "no": a carrier's bot heard "No." twice (2026-12-23).
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'say', 'words': 'No'}, {'action': 'say', 'words': 'no'},
                              {'action': 'say', 'words': 'Yes'}]
        self.hears(live, 'Does your number contain a letter? Please say yes or', 'menu')
        await until(lambda: len(self.h.guide.asked) == 1 and session._menu_task.done(), 4)
        self.hears(live, 'no.', 'menu')
        await until(lambda: len(self.h.guide.asked) == 2 and session._menu_task.done(), 4)
        self.hears(live, 'Is that right? Please say yes or no.', 'menu')
        await until(lambda: len(self.h.guide.asked) == 3 and session._menu_task.done(), 4)
        said = [c.rsplit(': ', 1)[1] for _k, c in live.appends if 'nothing before or after it' in c]
        self.assertEqual(said, ['No', 'Yes'])
        await self.end(ws, task)

    async def test_the_voices_words_are_a_line_once_it_has_finished(self):
        with unittest.mock.patch('phone_line.AGENT_LINE_QUIET', 0.05):
            record, session, ws, live, task = await self.call()
            self.says(live, "Hi, I'm calling on behalf of Robin.")
            await until(lambda: ('agent', "Hi, I'm calling on behalf of Robin.") in self.lines(session))
            self.says(live, 'Is this a good time?')  # later words are a line of their own
            await until(lambda: ('agent', 'Is this a good time?') in self.lines(session))
            await self.end(ws, task)

    async def test_a_speech_made_to_nobody_is_not_played_to_the_person(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.at_menu)
        self.says(live, 'A long story.', seconds=9)
        await until(lambda: session._menu_held_seconds > 8)
        self.hears(live, 'Hi, this is Dana.', 'person')
        await until(lambda: any('after the phone menu' in c for _k, c in live.appends))
        self.assertEqual(self.played(ws), 0)
        await self.end(ws, task)

    async def test_a_key_worked_out_too_late_is_not_pressed(self):
        record, session, ws, live, task = await self.call()
        picked_up = asyncio.Event()

        async def slow():
            await picked_up.wait()
            return {'action': 'press', 'keys': '1'}
        self.h.guide.steps = [slow]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.h.guide.asked)
        self.hears(live, 'Hi, this is Dana.', 'person')
        await until(lambda: not session.at_menu)
        picked_up.set()
        await until(lambda: session._menu_task.done())
        self.assertEqual(self.keys(ws), [])
        await self.end(ws, task)

    async def test_a_failed_step_is_tried_again_then_the_voice_is_heard(self):
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [RuntimeError('503'), {'action': 'press', 'keys': '1'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        self.h.guide.steps = [RuntimeError('503'), {'action': 'press', 'keys': 'one'}]
        self.hears(live, 'For billing, press 2.', 'menu')
        await until(lambda: not session.at_menu)
        self.assertEqual(self.keys(ws), ['1'])
        self.assertEqual(len(self.events(record, 'call.menu_step_failed')), 3)
        await self.end(ws, task)

    async def test_a_menu_that_takes_words_is_told_them(self):
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'say', 'words': 'billing'}]
        self.hears(live, 'In a few words, tell me why you are calling.', 'menu')
        await until(lambda: any(c.endswith('nothing before or after it: billing') for _k, c in live.appends))
        self.says(live, 'Billing.')
        await until(lambda: self.played(ws) >= 10, 4)
        await self.end(ws, task)

    async def test_what_the_menu_wants_and_nobody_gave_is_asked_of_the_agent_once(self):
        record, session, ws, live, task = await self.call(canDo='Answer questions')
        ask = {'action': 'ask_agent', 'words': 'the account number'}
        self.h.guide.steps = [ask, ask]
        self.hears(live, 'Enter your account number.', 'menu')
        await until(lambda: len(self.h.guide.asked) == 1 and session._menu_task.done())
        self.hears(live, 'Enter your account number.', 'menu')
        await until(lambda: len(self.h.guide.asked) == 2 and session._menu_task.done())
        self.assertEqual([m['text'] for m in session.desk.messages],
                         ['The phone menu asks for this: the account number'])
        self.h.guide.steps = [{'action': 'press', 'keys': '4471#'}]
        await session.instruct('It is 4471.', silent=True)  # entered, though the menu says no more
        await until(lambda: self.keys(ws) == ['4', '4', '7', '1', '#'], 6)
        self.assertIn('It is 4471.', self.h.guide.asked[2][1])
        await self.end(ws, task)

    async def test_the_agent_is_asked_even_when_the_guide_does_not_say_what_for(self):
        # The fast model chose ask_agent with no words 3 times in 8 (2026-12-22): nobody was asked.
        record, session, ws, live, task = await self.call(canDo='Answer questions')
        self.h.guide.steps = [{'action': 'ask_agent', 'words': ''}]
        self.hears(live, 'Enter your account number.', 'menu')
        await until(lambda: len(self.h.guide.asked) == 1 and session._menu_task.done())
        self.h.guide.steps = [{'action': 'ask_agent', 'words': 'the number of the account'}]
        self.hears(live, 'Enter your account number.', 'menu')  # it repeats itself: asked once
        await until(lambda: len(self.h.guide.asked) == 2 and session._menu_task.done())
        self.assertEqual([m['text'] for m in session.desk.messages],
                         ['The phone menu asks for this: Enter your account number.'])
        self.h.guide.steps = [{'action': 'press', 'keys': '4471#'}]
        await session.instruct('It is 4471.', silent=True)
        await until(lambda: self.keys(ws) == ['4', '4', '7', '1', '#'], 6)
        await self.end(ws, task)

    async def test_the_key_that_ends_a_number_can_be_named_after_it(self):
        # The transcript shows a long entry only as how many keys it was; the guide is told which.
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'press', 'keys': '447-1982'}, {'action': 'press', 'keys': '#'},
                              {'action': 'wait'}]
        self.hears(live, 'Please enter your account number.', 'menu')
        await until(lambda: len(self.events(record, 'call.keys_pressed')) == 1, 6)
        self.assertNotIn('4471982', self.h.guide.asked[0][1])
        self.hears(live, 'Then press the pound key.', 'menu')
        await until(lambda: self.keys(ws) == [*'4471982#'], 4)
        self.assertIn('The number pressed last: 4471982', self.h.guide.asked[1][1])
        self.hears(live, 'One moment.', 'menu')
        await until(lambda: len(self.h.guide.asked) == 3 and session._menu_task.done())
        self.assertNotIn('4471982', self.h.guide.asked[2][1])  # a short choice is in the transcript
        self.assertEqual([e['keys'] for e in self.events(record, 'call.keys_pressed')],
                         ['7 keys', '#'])
        self.assertNotIn('4471982', str(session.ctx.transcript) + str(live.appends)
                         + str(self.h.service.events(record['id'])))
        await self.end(ws, task)

    def test_a_number_the_line_reads_back_is_compared_with_the_one_entered(self):
        for words, said in (
                ('You entered 4 4 7 1 9 8 2. If this is correct, press 1.', '4471982: the same'),
                ('You entered 4 4 7 1 9 2 8. If this is correct, press 1.', '4471928: not the same'),
                ('I have 447-1983. Press 1 for yes or 2 for no.', '4471983: not the same'),
                ('Four four seven one nine eight two, is that right?', '4471982: the same'),
                ('The account ending in 1982. Press 1.', '1982: the same'),
                ('I got 9 9 4 4 7 1 9 8 2. Is that right?', '994471982: not the same')):
            self.assertIn(f'The line now says the number {said}.',
                          phone_menu.menu_input([], words, entered='4471982#'))
        for words in ('Then press the pound key.', 'Press 1 for yes, 2 for no, 3 to go back.'):
            self.assertNotIn('The line now says', phone_menu.menu_input([], words, entered='4471982#'))
        self.assertNotIn('The line now says', phone_menu.menu_input([], 'Call 4 4 7 1 9 8 2.'))

    async def test_a_sentence_in_two_pieces_is_judged_with_its_start(self):
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'press', 'keys': '4471#'}]
        self.hears(live, 'Please enter your account number,', ('menu', 0.64))
        await until(lambda: self.events(record, 'call.line_judged'))
        self.assertFalse(session.at_menu)  # not sure enough alone
        self.hears(live, ' followed by the pound key.', 'menu')
        await until(lambda: self.keys(ws) == [*'4471#'], 6)
        self.assertEqual((self.h.judge.earlier[-1], self.h.judge.asked[-1]),
                         ([('other', 'Please enter your account number,')], 'followed by the pound key.'))
        await self.end(ws, task)

    async def test_after_a_menu_likely_a_menu_is_enough(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, 'For existing accounts, press 2. Or stay on the line.', ('menu', 0.56))
        await until(lambda: self.events(record, 'call.line_judged'))
        self.assertEqual((session.at_menu, session._menu_task), (False, None))
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}, {'action': 'press', 'keys': '2'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.events(record, 'call.keys_pressed'), 4)
        self.hears(live, 'For existing accounts, press 2. Or stay on the line.', ('menu', 0.56))
        await until(lambda: self.keys(ws) == ['1', '2'], 4)
        await self.end(ws, task)

    async def test_when_nobody_can_tell_who_talks_the_voice_is_heard(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.at_menu and session._menu_task.done())
        self.h.judge.kinds.append((None, 0.0))
        live.push({'type': 'session.input_transcript.delta', 'delta': 'Mm-hm, yes?'})
        self.says(live, "Hi, I'm calling on behalf of Robin.")
        await until(lambda: self.played(ws) >= 10, 4)
        await self.end(ws, task)

    async def test_a_menu_that_never_ends_ends_the_call(self):
        with unittest.mock.patch('phone_menu.MENU_MAX_STEPS', 2):
            record, session, ws, live, task = await self.call()
            self.h.guide.steps = [{'action': 'wait'}] + [{'action': 'press', 'keys': '1'}] * 3
            for asked in range(1, 5):  # waiting is not a step
                self.hears(live, self.MENU, 'menu')
                await until(lambda: len(self.h.guide.asked) == asked and session._menu_task.done(), 4)
            await asyncio.wait_for(task, 5)
        self.assertEqual(self.events(record, 'call.menu_gave_up'), [{'steps': 2}])

    async def test_a_hold_queue_after_the_menu_goes_on_hold(self):
        record, session, ws, live, task = await self.call()
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.at_menu)
        self.hears(live, 'All of our representatives are busy.', 'hold')
        await until(lambda: self.events(record, 'call.on_hold') and not session.at_menu)
        await self.end(ws, task)

    async def voice_presses(self):
        _record, _session, ws, live, task = await self.call()
        await self.end(ws, task)
        tools = [tool['name'] for tool in live.config['delegation']['responses']['tools']]
        self.assertIn('press_keys', tools)  # the voice's own way, or a backup that is checked
        backup = 'Call press_keys only when' in live.config['delegation']['responses']['instructions']
        self.assertEqual(backup, 'Your system gets you past them' in live.config['instructions'])
        return not backup

    async def backup(self, keys, heard='For billing, press 2.', kind=('other', 0.2), **brief):
        """What the voice's backend is told when it asks for keys on a call Smitline works itself."""
        record, session, ws, live, task = await self.call(**brief)
        self.hears(live, heard, kind)  # nobody could tell that it was a menu
        await until(lambda: self.events(record, 'call.line_judged'))
        live.push(press(keys))
        await until(lambda: live.outputs)
        output = json.loads(live.outputs[-1][1])
        pressed = self.keys(ws)
        await self.end(ws, task)
        return output, pressed

    async def test_the_voices_backend_can_press_a_key_the_line_named(self):
        output, pressed = await self.backup('2')
        self.assertEqual((output['ok'], pressed), (True, ['2']))

    async def test_the_voices_backend_cannot_press_a_key_the_line_did_not_name(self):
        output, pressed = await self.backup('5')
        self.assertEqual((output, pressed), ({'ok': False, 'error': 'The line has not named that key.'}, []))

    async def test_the_voices_backend_can_enter_a_number_the_brief_gives_and_no_other(self):
        facts = {'context': {'facts': ['Account number: 447-1982']}}
        output, pressed = await self.backup('4471982#', 'Enter your account number.', **facts)
        self.assertEqual((output['ok'], ''.join(pressed)), (True, '4471982#'))

    async def test_the_voices_backend_cannot_enter_a_number_nobody_gave(self):
        facts = {'context': {'facts': ['Account number: 447-1982']}}
        output, pressed = await self.backup('9990001#', 'Enter your account number.', **facts)
        self.assertEqual((output['error'], pressed), ('That number is not given for this call.', []))

    async def test_a_key_is_not_pressed_twice_for_one_menu(self):
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        live.push(press('1'))
        await until(lambda: live.outputs)
        self.assertFalse(json.loads(live.outputs[-1][1])['ok'])
        self.assertEqual(self.keys(ws), ['1'])
        await self.end(ws, task)

    async def test_a_hold_after_the_menu_with_no_listener_leaves_the_voice_heard(self):
        self.h.line.hold_listener_factory = lambda environ: None
        record, session, ws, live, task = await self.call()
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.at_menu)
        self.hears(live, 'All of our representatives are busy.', 'hold')
        await until(lambda: self.events(record, 'call.on_hold'))
        self.says(live, "Hi, I'm calling on behalf of Robin.")  # to the person who picked up
        await until(lambda: self.played(ws) >= 10, 4)
        await self.end(ws, task)

    async def rung(self, between=(), **overrides):
        """Why the owner's phone rang when a person answered after the menu, and `between`."""
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550199'
        record, session, ws, live, task = await self.call(**overrides)
        rung = []

        async def ring(why):
            rung.append(why)
        session.ring_owner = ring
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.at_menu)
        for words, kind in between + (('Hi, this is Dana.', 'person'), ('How can I help?', 'person')):
            judged = len(self.events(record, 'call.line_judged'))
            self.hears(live, words, kind)
            await until(lambda: len(self.events(record, 'call.line_judged')) > judged)
        await until(lambda: not session.at_menu)
        await asyncio.sleep(0.05)
        await self.end(ws, task)
        return rung

    async def asked_for_the_owner(self, *answers, said='Well, what is it about?'):
        """Why the owner's phone rang after a person was asked and answered as scripted."""
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550199'
        record, session, ws, live, task = await self.call(connectOwner=True)
        rung = []

        async def ring(why):
            rung.append(why)
        session.ring_owner = ring
        self.hears(live, 'Hi, this is Dana speaking.', 'person')
        await until(lambda: any('may put Robin on the line' in c for _k, c in live.appends))
        self.assertEqual(self.events(record, 'call.owner_asked_for'), [{}])
        self.assertEqual(rung, [])  # never before they agree
        for answer in answers:
            judged = len(self.events(record, 'call.line_judged'))
            self.h.judge.connects.append(answer)
            self.hears(live, said, 'person')
            await until(lambda: len(self.events(record, 'call.line_judged')) > judged)
            await asyncio.sleep(0.05)
        appends = [c for _k, c in live.appends]
        await self.end(ws, task)
        return rung, appends, record

    async def test_the_owners_phone_rings_only_after_the_person_agrees(self):
        rung, _appends, record = await self.asked_for_the_owner(('unclear', 0.9), ('yes', 0.6), ('yes', 0.95))
        self.assertEqual(rung, ['pickup'])
        self.assertEqual(self.events(record, 'call.owner_agreed_to'), [{}])

    async def test_a_single_word_agrees(self):
        rung, _appends, _record = await self.asked_for_the_owner(('yes', 0.95), said='Sure.')
        self.assertEqual(rung, ['pickup'])

    async def test_a_person_who_would_rather_not_is_not_asked_again(self):
        rung, appends, record = await self.asked_for_the_owner(('no', 0.9), ('yes', 0.95))
        self.assertEqual(rung, [])
        self.assertEqual(len([c for c in appends if 'Do not ask again' in c]), 1)
        self.assertEqual(self.events(record, 'call.owner_not_wanted'), [{}])

    async def test_a_person_straight_after_the_menu_rings_the_owner(self):
        self.assertEqual(await self.rung(connectOwner=True), ['pickup'])

    async def test_a_voice_bot_between_the_menu_and_the_person_changes_nothing(self):
        # A bank's line on 2026-12-22: menus, a voice bot, announcements, then a person.
        self.assertEqual(await self.rung(between=(
            ('I am your virtual assistant. Why are you calling?', ('person', 0.43)),
            ('This call may be recorded.', 'other')), connectOwner=True), ['pickup'])

    async def test_announcements_after_the_menu_are_not_answered_or_hung_up_on(self):
        # On a real call (2026-12-22) the voice thanked a bank's announcements and hung up on them,
        # with the call still waiting for an agent.
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550199'
        record, session, ws, live, task = await self.call(connectOwner=True)
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.at_menu)
        await session._leave_menu()  # a word was said to a voice bot
        self.hears(live, 'For tips on safe shopping, visit our website.', 'other')
        await until(lambda: session.at_menu)
        said = self.played(ws)
        self.says(live, 'Thanks so much, take care. Goodbye!')
        await asyncio.sleep(0.3)
        self.assertEqual(self.played(ws), said)
        self.assertFalse(session._hanging_up)
        await session._leave_menu()
        session._agent_latest = 'Goodbye!'
        session._watch_goodbye()
        self.assertIsNone(session._goodbye_watch)
        await self.end(ws, task)

    async def test_a_voicemail_after_the_menu_gets_the_voice_and_rings_nobody(self):
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550199'
        record, session, ws, live, task = await self.call(connectOwner=True)
        rung = []

        async def ring(why):
            rung.append(why)
        session.ring_owner = ring
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}, {'action': 'voicemail'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        self.hears(live, 'Dana is away today, so say what you need now.', 'other')
        await until(lambda: not session.at_menu and len(self.h.guide.asked) == 2, 4)
        await asyncio.sleep(0.1)
        self.assertEqual((rung, session._machine_on), ([], False))
        await self.end(ws, task)

    def test_the_voice_knows_who_to_ignore_and_when_the_owner_joins(self):
        told = voice_instructions(parsed(connectOwner=True), menus_handled=True)
        self.assertIn('voice bot', told)
        self.assertIn('Never say goodbye to one', told)
        self.assertIn('Connecting', told)
        self.assertNotIn('Connecting', voice_instructions(parsed(), menus_handled=True))

    async def test_a_voice_bot_that_gets_someone_is_not_the_someone(self):
        # "Okay, let me get someone to help you" was judged a person on a real call (2026-12-22).
        self.assertEqual(await self.rung(between=(
            ('Okay, let me get someone to help you', 'person'),
            ('This call may be recorded.', 'other')), connectOwner=True), ['pickup'])

    async def test_a_menus_options_that_come_in_pieces_are_read_together(self):
        record, session, ws, live, task = await self.call()
        for piece in ('For all other inquiries, press', '4'):
            asked = len(self.h.guide.asked)
            self.hears(live, piece, 'menu')
            await until(lambda: len(self.h.guide.asked) > asked and session._menu_task.done(), 4)
        self.assertTrue(self.h.guide.asked[-1][1].endswith('For all other inquiries, press 4'))
        await self.end(ws, task)

    async def test_each_person_reached_rings_once(self):
        self.assertEqual(await self.rung(between=(
            ('Hello, Dana speaking.', 'person'), ('Yes, go ahead.', 'person'),
            ('For billing, press 2.', 'menu')),
            connectOwner=True), ['pickup', 'pickup'])

    async def test_a_menu_is_not_kept_waiting_once_the_line_has_gone_quiet(self):
        record, session, ws, live, task = await self.call()

        async def waited(loud_ago, person=False):
            started = session._words_at = time.monotonic()
            session._line_loud_at, session._person_on = started - loud_ago, person
            await session._until_quiet()
            return time.monotonic() - started
        with unittest.mock.patch('phone_hold.JUDGE_QUIET', 0.6):
            self.assertLess(await waited(1.1), 0.4)              # the words came late: nearly at once
            self.assertGreater(await waited(-0.6), 0.55)         # still talking: more words to come
            self.assertGreater(await waited(1.1, True), 0.55)    # a person is not rushed
        await self.end(ws, task)

    async def test_a_recordings_opening_words_do_not_ring_the_owner(self):
        # "Bienvenue à la Banque", cut off halfway, was judged a person on a real call (2026-12-22).
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550199'
        record, session, ws, live, task = await self.call(connectOwner=True)
        rung = []

        async def ring(why):
            rung.append(why)
        session.ring_owner = ring
        with unittest.mock.patch('phone_hold.PERSON_QUIET', 0.3):
            for words, kind in (('Bienvenue à la Banque', 'person'), ('For English, press 2.', 'menu')):
                self.hears(live, words, kind)
                await until(lambda: self.events(record, 'call.line_judged')[-1:] and
                            self.events(record, 'call.line_judged')[-1]['kind'] == kind)
            await asyncio.sleep(0.8)
            self.assertEqual(rung, [])
            self.hears(live, 'Hi, this is Dana, how can I help?', 'person')
            await until(lambda: self.events(record, 'call.owner_asked_for'))
            self.assertEqual(rung, [])  # asked first
            self.hears(live, 'Sure, put them on.', 'person')
            await until(lambda: rung == ['pickup'])
        await self.end(ws, task)

    async def test_ringing_the_owner_never_restarts_the_address_the_call_runs_through(self):
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550199'
        record, session, ws, live, task = await self.call(connectOwner=True)
        asked = []

        async def replaced():
            asked.append(1)
            return 'https://another.example'
        self.h.line._find_public_url = replaced
        self.assertTrue(await session.ring_owner('pickup'))
        self.assertEqual(asked, [])
        self.assertTrue(self.h.twilio.created[-1]['status_callback'].startswith(session.public_base))
        await self.end(ws, task)

    async def test_the_reasoning_model_picks_the_key_when_the_fast_one_fails(self):
        record, session, ws, live, task = await self.call()
        used = []
        session.line.menu_guide_factory = lambda key, model: used.append(model) or self.h.guide
        self.h.guide.steps = [TimeoutError(), {'action': 'press', 'keys': '1'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        self.assertEqual(used, ['gpt-6-luna', session.backend_model])
        self.assertEqual(session.menu_usage(), {})
        self.assertEqual(session.backend_tokens['input'], 900)
        self.hears(live, self.MENU, 'menu')
        await until(lambda: session.menu_usage(), 4)
        self.assertEqual(session.menu_usage(), {'menuModel': 'gpt-6-luna', 'menuTokens': {
            'input': 900, 'cached': 0, 'output': 20}})
        self.assertEqual([step.get('model') for step in session.backend_steps.steps], [None, 'gpt-6-luna'])
        await self.end(ws, task)

    async def test_a_key_the_menu_has_not_named_is_not_pressed(self):
        async def step(line, model='m', **said):
            async def post(_payload):
                return {'output': [{'type': 'message', 'content': [
                    {'type': 'output_text', 'text': json.dumps({'words': '', **said})}]}]}
            guide = phone_menu.MenuGuide('key', model=model, post=post)
            found, _tokens = await guide.step('', phone_menu.menu_input([], line))
            return found['action']
        fast = phone_menu.MENU_MODEL
        for line, key in (('If this is correct, press 1.', '1'), ('For English, press two.', '2'),
                          ('Pour le service en français, faites le trois.', '3'),
                          ('Then press the pound key.', '#'), ('How can I help?', '0'),
                          ('Enter your account number.', '4471982#')):
            self.assertEqual(await step(line, fast, offer='', action='press', keys=key), 'press', line)
        # The fast model guesses at half a sentence: the reasoning model is asked, and is believed
        # when it copies what named the key.
        for line in ('For service in English', 'Your order 4471982 is on its way. For help,'):
            with self.assertRaises(phone_menu.NotNamed):
                await step(line, fast, offer='For service in English', action='press', keys='3')
        self.assertEqual(await step('For service in English', offer='', action='press', keys='1'), 'wait')
        self.assertEqual(await step('Drücken Sie zwei.', offer='Drücken Sie zwei', action='press',
                                    keys='2'), 'press')
        with self.assertRaises(ValueError):  # nothing to say is no answer either
            await step('For billing, say billing.', offer='say billing', action='say', keys='')

    def test_the_fast_model_is_paid_for_at_its_own_price(self):
        from call_costs import call_cost
        cost = call_cost({'channel': 'meeting', 'usage': {
            'menuTokens': {'input': 1_000_000, 'output': 1_000_000}, 'menuModel': 'gpt-6-luna',
            'holdJudgeTokens': {'input': 1_000_000, 'output': 1_000_000}}})
        amounts = {item['kind']: item['amount'] for item in cost['items']}
        self.assertEqual((amounts['menu'], amounts['hold_judge']), (0.6, 0.1))

    async def test_the_step_is_asked_for_while_the_judge_decides(self):
        record, session, ws, live, task = await self.call()
        decide, go = self.h.judge.decide, asyncio.Event()

        async def slow(earlier, latest):
            await go.wait()
            return await decide(earlier, latest)
        self.h.judge.decide = slow
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
        self.hears(live, self.MENU, 'menu')
        await until(lambda: self.h.guide.asked)
        self.assertEqual((self.keys(ws), session.at_menu), ([], False))  # not before it is a menu
        go.set()
        await until(lambda: self.keys(ws) == ['1'], 4)
        self.assertEqual(len(self.h.guide.asked), 1)
        await self.end(ws, task)

    async def test_a_step_asked_for_ahead_is_not_taken_with_a_person(self):
        record, session, ws, live, task = await self.call()
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
        self.hears(live, 'Hi, this is Dana.', 'person')
        await until(lambda: self.events(record, 'call.line_judged'))
        self.hears(live, 'What can I do for you?', 'person')
        await until(lambda: len(self.events(record, 'call.line_judged')) == 2)
        self.assertEqual(self.keys(ws), [])
        self.assertLessEqual(len(self.h.guide.asked), 1)  # and none with a person on
        await self.end(ws, task)

    async def test_without_connect_owner_nobody_is_rung_after_the_menu(self):
        self.assertEqual(await self.rung(), [])

    async def test_the_voice_has_no_key_tool(self):
        self.assertFalse(await self.voice_presses())

    async def test_with_the_judge_off_the_voices_backend_presses(self):
        self.h.env['SMITLINE_HOLD_JUDGE_MODEL'] = 'off'
        self.assertTrue(await self.voice_presses())

    async def test_what_a_menu_says_during_a_step_gets_a_step_of_its_own(self):
        record, session, ws, live, task = await self.call()
        said_more = asyncio.Event()

        async def slow():
            await said_more.wait()
            return {'action': 'wait'}
        self.h.guide.steps = [slow, {'action': 'press', 'keys': '2'}]
        self.hears(live, 'Our menu has changed.', 'menu')
        await until(lambda: self.h.guide.asked)
        self.hears(live, 'For billing, press 2.', 'menu')
        await until(lambda: session._menu_next)
        said_more.set()
        await until(lambda: self.keys(ws) == ['2'], 4)
        await self.end(ws, task)

    async def test_words_heard_while_the_judge_was_asked_are_not_lost(self):
        record, session, ws, live, task = await self.call()
        decide, asked = self.h.judge.decide, asyncio.Event()

        async def slow(earlier, latest):
            if not asked.is_set():
                asked.set()
                await asyncio.sleep(5)
            return await decide(earlier, latest)
        self.h.judge.decide = slow
        live.push({'type': 'session.input_transcript.delta', 'delta': 'For English,'})
        await asyncio.wait_for(asked.wait(), 3)
        live.push({'type': 'session.input_transcript.delta', 'delta': ' press 1.'})
        await until(lambda: self.h.judge.asked)
        self.assertEqual(self.h.judge.asked, ['For English, press 1.'])
        await self.end(ws, task)


class TalkedOverHelloTests(unittest.IsolatedAsyncioTestCase):
    """The line talks over the voice's hello (phone_menu.py, _listen_first). On simulated calls
    (2026-12-23) a person then heard the end of the old hello from the middle of a sentence, waited up
    to 6 seconds for it, and once never heard what the call was about."""

    OLD, NEW, NEWER = 0x2a, 0x2b, 0x2c  # each hello's sound, to tell what was heard of which
    HELLO = "Hi, I'm calling on behalf of Robin about a table. I'm Robin's AI assistant."

    asyncSetUp, asyncTearDown = WorkedMenuTests.asyncSetUp, WorkedMenuTests.asyncTearDown
    call, events, hears = WorkedMenuTests.call, WorkedMenuTests.events, WorkedMenuTests.hears
    keys, lines, end = WorkedMenuTests.keys, WorkedMenuTests.lines, WorkedMenuTests.end

    def talks(self, ws, seconds):
        from test_barge_in import SPEECH
        self.frames(ws, SPEECH, seconds)

    def stops(self, ws, seconds=0.5):
        from test_barge_in import QUIET
        self.frames(ws, QUIET, seconds)

    def frames(self, ws, frame, seconds):
        for _ in range(int(seconds * 50)):
            ws.push({'event': 'media', 'media': {'track': 'inbound',
                                                 'payload': base64.b64encode(frame).decode()}})

    def says(self, live, sound, words='', seconds=0.2, start_ms=None):
        if words:
            live.push({'type': 'session.output_transcript.delta', 'delta': words, 'start_ms': start_ms})
        live.push({'type': 'session.output_audio.delta',
                   'delta': base64.b64encode(bytes([sound]) * int(8000 * seconds)).decode()})

    def heard(self, ws, sound):
        """Seconds of this hello that went out on the line."""
        return 0.02 * sum(1 for m in ws.sent if m['event'] == 'media'
                          and base64.b64decode(m['media']['payload'])[0] == sound)

    def told(self, live):
        return [c for k, c in live.appends if k == 'session.instructions.append' and 'talking over your hello' in c]

    def asked(self, live):
        return [c for k, c in live.appends if 'open again' in c]

    async def talked_over(self, talk=0.6, words="Hi, I'm calling on behalf of", **overrides):
        """A call whose hello was just talked over; the voice has been told, and goes on for a moment."""
        record, session, ws, live, task = await self.call(**overrides)
        self.stops(ws)
        self.says(live, self.OLD, words, seconds=1.0)
        await until(lambda: self.heard(ws, self.OLD) > 0.1)
        self.talks(ws, talk)
        await until(lambda: self.events(record, 'call.listening_first'))
        await until(lambda: self.told(live))
        live.push({'type': 'session.instructions.appended'})
        self.says(live, self.OLD, ' Robin about')
        return record, session, ws, live, task

    async def new_hello(self, live, sound=NEW, pause=0.55):
        await asyncio.sleep(pause)
        self.says(live, sound, self.HELLO, seconds=0.4)

    async def test_a_person_hears_one_whole_hello_from_its_first_word(self):
        record, session, ws, live, task = await self.talked_over()
        await asyncio.sleep(0.05)
        before = self.heard(ws, self.OLD)
        self.stops(ws)
        self.hears(live, 'Bella Napoli, hello?', 'person')
        await self.new_hello(live)
        await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6)     # all of the new one
        self.assertEqual(self.heard(ws, self.OLD), before)              # and no more of the old one
        self.assertLess(before, 1.0)
        await asyncio.sleep(0.1)
        self.assertEqual((len(self.told(live)), self.asked(live)), (1, []))  # asked for once
        self.assertFalse(session._cut_in)                               # a whole hello, so no more to add
        self.assertIn('that you are calling on behalf of Robin, why,', self.told(live)[0])
        self.assertIn('that you are their AI assistant', self.told(live)[0])
        self.assertFalse(session.at_menu)
        await self.end(ws, task)
        said = [text for speaker, text in self.lines(session) if speaker == 'agent']
        self.assertEqual(said[-1], self.HELLO)
        self.assertNotIn('Robin about', ' '.join(said[:-1]))            # what nobody heard was not said

    async def test_the_new_hello_waits_for_what_is_talking_to_be_known(self):
        # The voice may begin before the judge has answered: it is kept, and played from its start.
        quiet = unittest.mock.patch('phone_menu.HELLO_QUIET', 9)
        quiet.start()
        self.addCleanup(quiet.stop)
        record, session, ws, live, task = await self.talked_over()
        judged = asyncio.Event()

        async def decide(earlier, latest, also=()):
            await judged.wait()
            return 'person', 0.95
        self.h.judge.decide = decide
        self.stops(ws)
        self.hears(live, 'Bella Napoli, hello?', 'person')
        await self.new_hello(live)
        await until(lambda: session._menu_held_seconds > 0.3)
        self.assertEqual(self.heard(ws, self.NEW), 0)
        judged.set()
        await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6)
        await self.end(ws, task)

    async def test_a_slow_judge_does_not_keep_them_waiting(self):
        async def decide(earlier, latest, also=()):
            await asyncio.sleep(30)
        record, session, ws, live, task = await self.talked_over()
        self.h.judge.decide = decide
        self.stops(ws)
        self.hears(live, 'Bella Napoli, hello?', 'person')
        await self.new_hello(live)
        await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6, 1.5)
        await self.end(ws, task)

    async def test_a_voice_that_says_nothing_in_a_greetings_pause_is_not_hurried(self):
        # It hears that a recording is talking, whatever its first words were judged to be.
        record, session, ws, live, task = await self.talked_over(talk=1.5)
        self.stops(ws)
        self.hears(live, 'Thank you for calling Bella Napoli.', 'person')
        await until(lambda: session._person_there)
        await asyncio.sleep(1.2)
        self.assertEqual((session.at_menu, self.asked(live)), (True, []))
        await self.end(ws, task)

    async def test_a_new_hello_that_starts_over_a_greeting_is_stopped(self):
        with unittest.mock.patch('phone_menu.LISTEN_FIRST_QUIET', 0.8):
            record, session, ws, live, task = await self.talked_over(talk=1.5)
            self.stops(ws)
            await until(lambda: self.asked(live), 2)         # nothing for a while: it is asked to open
            self.talks(ws, 0.6)                              # and the greeting goes on
            await asyncio.sleep(0.5)
            self.says(live, self.NEW, 'Hi,', seconds=0.4)
            await until(lambda: self.heard(ws, self.NEW) > 0)
            self.talks(ws, 0.1)
            await until(lambda: len(self.events(record, 'call.listening_first')) == 2)
            self.assertTrue(session.at_menu)
            await self.end(ws, task)

    async def test_one_word_is_a_hello(self):
        # "Hello?" was too short to be judged, so the person waited for the line to be quiet for 2.5 s.
        record, session, ws, live, task = await self.talked_over()
        self.stops(ws)
        self.hears(live, 'Hello?', 'person')
        await self.new_hello(live)
        await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6, 0.6)
        self.assertEqual(self.h.judge.asked, ['Hello?'])
        await self.end(ws, task)

    async def test_words_that_are_never_written_down(self):
        with unittest.mock.patch('phone_menu.HELLO_QUIET', 0.9):
            record, session, ws, live, task = await self.talked_over()
            self.stops(ws)
            await self.new_hello(live)                   # the voice heard them finish
            await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6, 1.5)
            self.assertEqual((self.h.judge.asked, self.asked(live)), ([], []))
            await self.end(ws, task)

    async def test_words_that_come_late_from_a_menu_stop_the_voice_again(self):
        with unittest.mock.patch('phone_menu.HELLO_QUIET', 0.6):
            record, session, ws, live, task = await self.talked_over()
            self.stops(ws)
            await self.new_hello(live)
            await until(lambda: self.heard(ws, self.NEW) > 0)
            self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
            self.hears(live, WorkedMenuTests.MENU, 'menu')
            await until(lambda: self.keys(ws) == ['1'], 4)
            await self.end(ws, task)

    async def test_a_recorded_greeting_with_a_pause_is_not_talked_to(self):
        # "Thank you for calling Bella Napoli." passes for a person; the options come after a pause.
        record, session, ws, live, task = await self.talked_over(talk=1.5)
        self.stops(ws)
        self.hears(live, 'Thank you for calling Bella Napoli.', 'person')
        await until(lambda: session._person_there)
        self.talks(ws, 1.0)                              # it goes on
        await until(lambda: not session._person_there)
        self.assertFalse(session._person_on)
        await self.new_hello(live)                       # were the voice to begin now, nobody hears it
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
        self.stops(ws)
        self.hears(live, 'For reservations, press 1.', 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        self.assertEqual(self.heard(ws, self.NEW), 0)
        self.assertEqual(self.asked(live), [])
        await self.end(ws, task)

    async def test_a_hello_begun_in_a_greetings_pause_is_dropped_when_it_goes_on(self):
        record, session, ws, live, task = await self.talked_over(talk=1.5)
        self.stops(ws)
        await self.new_hello(live)
        await until(lambda: session._menu_held_seconds > 0)
        self.talks(ws, 0.6)
        await until(lambda: len(self.told(live)) == 2)   # and the voice is told so
        self.assertEqual((session._menu_held, self.heard(ws, self.NEW)), ([], 0))
        live.push({'type': 'session.instructions.appended'})
        self.stops(ws)
        self.hears(live, 'Maria speaking.', 'person')
        await self.new_hello(live, self.NEWER)
        await until(lambda: self.heard(ws, self.NEWER) >= 0.4 - 1e-6)
        self.assertEqual(self.heard(ws, self.NEW), 0)
        await self.end(ws, task)

    async def test_a_menu_over_the_hello_hears_nothing_of_it(self):
        record, session, ws, live, task = await self.talked_over(talk=2.0)
        before = self.heard(ws, self.OLD)
        self.h.guide.steps = [{'action': 'press', 'keys': '1'}]
        self.stops(ws)
        self.hears(live, WorkedMenuTests.MENU, 'menu')
        await until(lambda: self.keys(ws) == ['1'], 4)
        await self.new_hello(live)
        await asyncio.sleep(0.2)
        self.assertEqual((self.heard(ws, self.NEW), self.heard(ws, self.OLD)), (0, before))
        self.assertTrue(session._machine_on)
        await self.end(ws, task)

    async def test_a_person_who_talks_again_as_the_new_hello_starts_gets_another(self):
        record, session, ws, live, task = await self.talked_over()
        self.stops(ws)
        self.hears(live, 'Bella Napoli, hello?', 'person')
        await self.new_hello(live)
        await until(lambda: self.heard(ws, self.NEW) > 0.1)
        self.says(live, self.NEW, seconds=1.0)
        self.talks(ws, 0.6)
        await until(lambda: len(self.events(record, 'call.listening_first')) == 2)
        self.assertFalse(session.disclosed.is_set())     # it was in the hello they talked over
        live.push({'type': 'session.instructions.appended'})
        await asyncio.sleep(0.05)
        new = self.heard(ws, self.NEW)
        self.stops(ws)
        self.hears(live, 'Yes? Who is this?', 'person')
        await self.new_hello(live, self.NEWER)
        await until(lambda: self.heard(ws, self.NEWER) >= 0.4 - 1e-6)
        self.assertEqual(self.heard(ws, self.NEW), new)
        self.assertTrue(session.disclosed.is_set())
        await self.end(ws, task)

    async def test_later_in_the_new_hello_stopping_is_the_voice_models_to_decide(self):
        with unittest.mock.patch('phone_menu.HELLO_START', 0.0):
            record, session, ws, live, task = await self.talked_over()
            self.stops(ws)
            self.hears(live, 'Bella Napoli, hello?', 'person')
            await self.new_hello(live)
            await until(lambda: self.heard(ws, self.NEW) > 0.1)
            self.says(live, self.NEW, seconds=1.0)
            self.talks(ws, 0.6)
            await asyncio.sleep(0.2)
            self.assertEqual(len(self.events(record, 'call.listening_first')), 1)
            await self.end(ws, task)

    async def test_noise_stops_the_hello_a_few_times_at_most(self):
        with unittest.mock.patch.multiple('phone_menu', HELLO_QUIET=0.3, NOTE_TAKEN=0.2):
            record, session, ws, live, task = await self.talked_over()
            for _ in range(4):
                self.stops(ws)
                seen = self.heard(ws, self.NEW)
                await self.new_hello(live)
                await until(lambda: self.heard(ws, self.NEW) > seen)
                self.says(live, self.NEW, seconds=0.5)
                self.talks(ws, 0.6)
                await asyncio.sleep(0.1)
            self.assertEqual(len(self.events(record, 'call.listening_first')), phone_menu.LISTEN_FIRST_TIMES)
            await self.end(ws, task)

    async def test_a_voice_that_says_no_new_hello_is_asked_for_one(self):
        with unittest.mock.patch.multiple('phone_menu', LISTEN_FIRST_QUIET=0.9, HELLO_LATE=1.0):
            record, session, ws, live, task = await self.talked_over()
            self.stops(ws)
            self.hears(live, 'Bella Napoli, hello?', 'person')
            await until(lambda: self.asked(live), 1.5)
            self.assertFalse(session.at_menu)
            await self.new_hello(live)
            await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6)
            await asyncio.sleep(1.5)
            self.assertEqual(len(self.asked(live)), 1)
            await self.end(ws, task)

    async def test_a_new_hello_that_does_not_say_who_is_calling_is_asked_for_again(self):
        with unittest.mock.patch('phone_menu.HELLO_LATE', 1.2):
            record, session, ws, live, task = await self.talked_over()
            self.stops(ws)
            self.hears(live, 'Bella Napoli, hello?', 'person')
            await asyncio.sleep(0.55)
            self.says(live, self.NEW, 'Hello?')
            await until(lambda: self.heard(ws, self.NEW) > 0)
            self.assertEqual(self.asked(live), [])
            await until(lambda: self.asked(live), 2.5)
            await self.end(ws, task)

    async def test_a_whole_new_hello_is_not_asked_for_again_over_a_misspelled_name(self):
        with unittest.mock.patch('phone_menu.HELLO_LATE', 1.2):
            record, session, ws, live, task = await self.talked_over()
            self.stops(ws)
            self.hears(live, 'Bella Napoli, hello?', 'person')
            self.HELLO = self.HELLO.replace('Robin', 'Robyn')
            await self.new_hello(live)
            await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6)
            await asyncio.sleep(2.0)
            self.assertEqual(self.asked(live), [])
            await self.end(ws, task)

    async def test_a_hold_after_the_voice_was_stopped_says_nothing_to_it(self):
        record, session, ws, live, task = await self.talked_over(talk=1.5)
        self.stops(ws)
        self.hears(live, 'Please hold for the next available agent.', 'hold')
        await until(lambda: session.holdbook.on_hold)
        await asyncio.sleep(0.3)
        self.assertEqual((session.at_menu, session._opening_cut, self.asked(live)), (False, False, []))
        self.assertEqual(session._opened_again_at, 0.0)
        await self.end(ws, task)

    async def test_what_was_talked_over_does_not_count_as_said(self):
        # They hang up before the new hello: the AI part of the old one was not heard whole.
        record, session, ws, live, task = await self.talked_over(words=self.HELLO)
        self.assertFalse(session.disclosed.is_set())
        self.assertTrue(session._owes_disclosure())
        self.stops(ws)
        await self.new_hello(live)                       # nor does one that was never played
        await until(lambda: session._menu_held_seconds > 0)
        self.assertFalse(session.disclosed.is_set())
        await self.end(ws, task)
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertIs(done['result']['disclosureVerified'], False)

    async def test_the_transcript_keeps_only_the_words_that_were_played(self):
        record, session, ws, live, task = await self.call()
        self.stops(ws)
        for n, word in enumerate(('Hi,', " I'm", ' calling', ' on', ' behalf', ' of', ' Robin')):
            self.says(live, self.OLD, word, seconds=0.2, start_ms=1000 + 200 * n)
        await until(lambda: self.heard(ws, self.OLD) > 0.5)
        await asyncio.sleep(0.3)
        self.talks(ws, 0.6)
        await until(lambda: self.events(record, 'call.listening_first'))
        said = self.lines(session)[-1][1]
        self.assertTrue(said.startswith('Hi,'), said)
        self.assertNotIn('Robin', said)
        await self.end(ws, task)

    def says_the_hello(self, ws, live, *more):
        """The whole hello, a word at a time with its timing, 0.1 s each; then `more`."""
        words = [' ' + word for word in self.HELLO.split()] + [' ' + word for word in more]
        for n, word in enumerate(words):
            self.says(live, self.OLD, word, seconds=0.1, start_ms=1000 + 100 * n)

    async def test_who_answers_the_question_early_does_not_hear_the_hello_again(self):
        # The hello ends with what the call is for (opening_question): people answer before it is over.
        record, session, ws, live, task = await self.call()
        self.stops(ws)
        self.says_the_hello(ws, live, *'Do you have one free tonight at seven or at half past seven for four people?'.split())
        await until(lambda: self.heard(ws, self.OLD) > 1)
        await until(lambda: session._opening_out - session.pacer.unplayed_seconds() > 1.6)  # the AI part too
        self.talks(ws, 0.6)
        await asyncio.sleep(0.4)
        self.assertEqual((self.events(record, 'call.listening_first'), self.told(live)), ([], []))
        self.assertFalse(session.at_menu)
        self.assertTrue(session.disclosed.is_set())
        await self.end(ws, task)

    async def test_who_talks_before_the_ai_part_has_been_played_still_does(self):
        record, session, ws, live, task = await self.call()
        self.stops(ws)
        self.says_the_hello(ws, live, 'Are', 'you', 'open?')     # all of it is written down at once
        await until(lambda: self.heard(ws, self.OLD) > 0.4)      # but little of it has been played
        self.talks(ws, 0.6)
        await until(lambda: self.events(record, 'call.listening_first'))
        await until(lambda: self.told(live))
        await self.end(ws, task)

    async def test_the_new_hello_ends_with_the_question_too(self):
        record, session, ws, live, task = await self.talked_over()
        self.assertIn('end the opening with that, as one short question', self.told(live)[0])
        await self.end(ws, task)
        from phone_prompts import whole_hello
        self.assertNotIn('question', whole_hello(CallBrief.from_dict(brief(connectOwner=True))))  # which asks for the owner
        self.assertNotIn('question', whole_hello(CallBrief.from_dict(brief()), calling_owner=True))

    def cued(self, live):
        from phone_reply import answer_cue
        return [c for k, c in live.appends if c == answer_cue()]

    async def test_a_new_hello_and_an_answer_are_not_asked_for_at_once(self):
        # The voice says nothing at all: it is asked for its hello, and only later for an answer.
        with (unittest.mock.patch.multiple('phone_menu', LISTEN_FIRST_QUIET=0.6, HELLO_LATE=0.8),
              unittest.mock.patch.multiple('phone_reply', ANSWER_DUE_SECONDS=0.5, TURN_CHECK_AHEAD=0.2,
                                           WORDS_LAG=0.05, ANSWER_UNSURE_SECONDS=1.0,
                                           STILL_TALKING_SECONDS=1.0)):
            record, session, ws, live, task = await self.talked_over()
            await asyncio.sleep(0.2)
            self.stops(ws)
            self.hears(live, 'Bella Napoli, hello?', 'person')
            await until(lambda: len(self.asked(live)) == 2, 4)
            self.assertEqual(self.cued(live), [])
            await until(lambda: self.cued(live), 2)
            await asyncio.sleep(0.8)
            self.assertEqual((len(self.asked(live)), len(self.cued(live))), (2, 1))
            await self.end(ws, task)

    async def test_a_new_hello_is_the_answer_to_who_talked_over_the_old_one(self):
        with unittest.mock.patch.multiple('phone_reply', ANSWER_DUE_SECONDS=0.5, TURN_CHECK_AHEAD=0.2,
                                          WORDS_LAG=0.05, ANSWER_UNSURE_SECONDS=1.0,
                                          STILL_TALKING_SECONDS=1.0):
            record, session, ws, live, task = await self.talked_over()
            self.stops(ws)
            self.hears(live, 'Bella Napoli, hello?', 'person')
            await self.new_hello(live)
            await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6)
            await asyncio.sleep(1.0)
            self.assertEqual((self.cued(live), self.asked(live)), ([], []))
            await self.end(ws, task)
            done = await self.h.service.wait(record['id'], timeout=5, owner='local')
            self.assertIn('replyDelayMs', done['usage']['audio'])  # and its delay was measured

    async def test_at_a_voicemail_the_voice_leaves_its_message(self):
        record, session, ws, live, task = await self.talked_over(talk=2.0)
        self.stops(ws)
        self.hears(live, 'Please leave a message after the tone.', 'other')
        await until(lambda: session.voicemail_heard and not session.at_menu)
        await until(lambda: len(self.asked(live)) == 1)
        await self.new_hello(live)
        await until(lambda: self.heard(ws, self.NEW) >= 0.4 - 1e-6)
        await self.end(ws, task)

    async def test_the_hello_on_a_call_to_the_owners_own_phone_is_asked_for_as_it_was(self):
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550142'
        record, session, ws, live, task = await self.talked_over(words='Hey Robin,')
        self.assertIn('a short hello by first name (Robin) and why you are calling.', self.told(live)[0])
        self.assertNotIn('on behalf of', self.told(live)[0])
        self.assertTrue(session.disclosed.is_set())      # nothing to disclose to them
        await self.end(ws, task)

    # Cutting in further into the hello ---------------------------------------------------------

    CUT = "Hi, I'm calling on behalf of Robin about a table for this Friday."

    async def cut_in_on(self, hello=CUT, words='Sorry, who is this?', talk=0.6, **overrides):
        """A person answers, the voice says HELLO, and they talk for `talk` seconds over it."""
        record, session, ws, live, task = await self.call(**overrides)
        self.stops(ws)
        self.hears(live, 'Bella Napoli, hello?', 'person')
        await until(lambda: self.h.judge.asked)
        self.says(live, self.OLD, hello, seconds=1.5)
        await until(lambda: self.heard(ws, self.OLD) > 0.1)
        self.talks(ws, talk)
        self.stops(ws)
        await until(lambda: not session.detector.speaking and session.detector.last_speech_ms)
        self.says(live, self.OLD, seconds=0.5)
        self.hears(live, words, 'person')
        await until(lambda: words in session._other_turn)
        await asyncio.sleep(0.05)
        return record, session, ws, live, task

    def ai_notes(self, live):
        return [c for _, c in live.appends if "not heard yet that you are Robin's AI assistant" in c]

    async def test_who_cuts_in_before_the_ai_part_hears_it_next(self):
        record, session, ws, live, task = await self.cut_in_on()
        self.assertEqual(self.events(record, 'call.listening_first'), [])  # they had said hello before
        self.assertEqual(len(self.ai_notes(live)), 1)
        await until(lambda: self.events(record, 'call.interrupted'))   # the voice stops for them
        self.hears(live, 'Hello?', 'person')                           # the same interruption goes on
        await until(lambda: 'Hello?' in session._other_turn)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.ai_notes(live)), 1)
        self.says(live, self.NEW, ' For two people.')
        self.hears(live, 'And what time?', 'person')
        await until(lambda: 'And what time?' in session._other_turn)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.ai_notes(live)), 1)     # not again: they did not cut in
        self.says(live, self.NEW, " I'm Robin's AI assistant. At seven.")
        await until(lambda: session.disclosed.is_set())
        await self.end(ws, task)

    async def test_who_cuts_in_again_before_it_was_said_has_it_said_later(self):
        record, session, ws, live, task = await self.cut_in_on()
        for times in range(2, 6):
            self.says(live, self.NEW, ' Oh, and', seconds=1.5)
            await until(lambda: session.pacer.speech_pending())
            self.talks(ws, 0.6)
            self.stops(ws)
            await until(lambda: session._cut_in and not session.detector.speaking)
            self.says(live, self.NEW, seconds=0.3)
            self.hears(live, 'And for how many?', 'person')
            await until(lambda: 'And for how many?' in session._other_turn)
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.ai_notes(live)), min(times, 3))
            session._other_turn = ''
        await self.end(ws, task)

    async def test_a_murmur_is_not_cutting_in(self):
        record, session, ws, live, task = await self.cut_in_on(words='Mm-hmm', talk=0.24)
        self.assertEqual((session._cut_in, self.ai_notes(live)), (False, []))
        await self.end(ws, task)

    async def test_a_short_word_the_voice_stops_for_is_cutting_in(self):
        record, session, ws, live, task = await self.cut_in_on(words='Who?', talk=0.24)
        await until(lambda: self.events(record, 'call.interrupted'))
        self.hears(live, 'Who is this?', 'person')
        await until(lambda: len(self.ai_notes(live)) == 1)
        await self.end(ws, task)

    async def test_who_cuts_in_after_the_ai_part_has_heard_it(self):
        record, session, ws, live, task = await self.cut_in_on(
            "Hi, I'm calling for Robyn about a table for Friday. I'm an AI assistant.")  # Robin, misheard
        self.assertGreater(session.detector.last_speech_ms, 300)
        self.assertEqual(self.ai_notes(live), [])
        await self.end(ws, task)

    async def test_the_owner_on_their_own_phone_is_told_nothing(self):
        self.h.env['SMITLINE_OWNER_PHONE'] = '+14155550142'
        record, session, ws, live, task = await self.cut_in_on(
            'Hey Robin, your table for this Friday at seven is booked.')
        self.assertEqual((session._cut_in, self.ai_notes(live)), (True, []))
        await self.end(ws, task)

    async def test_a_machine_is_not_told_that_the_voice_is_an_ai(self):
        record, session, ws, live, task = await self.cut_in_on()
        for flag in ('voicemail_heard', 'at_menu', '_machine_on', '_hanging_up'):
            session._cut_in, session._reminders, was = True, 0, getattr(session, flag)
            setattr(session, flag, True)
            session._remind_opening()
            setattr(session, flag, was)
            self.assertEqual(session._reminders, 0, flag)
        session._remind_opening()                          # and a person is
        self.assertEqual(session._reminders, 1)
        await self.end(ws, task)


if __name__ == '__main__':
    unittest.main()
