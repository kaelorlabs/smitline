"""Operational logging: what the daemon logs about calls and meetings, and what it never logs."""
import asyncio
import io
import json
import logging
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import ops_log
from join_diagnostics import describe_page, page_place, watch_join
from meeting_line import MeetingLine, not_joined_error
from test_call_service import FakeDaemon, ServiceHarness, ZOOM, brief
from test_phone import PhoneHarness, FakeLive


class ScrubTests(unittest.TestCase):
    def test_phone_numbers_in_every_usual_form_are_replaced(self):
        for number in ('+14155550142', '+1 (415) 555-0142', '+44 20 7946 0958', '(415) 555-0142',
                       '415-555-0142', '415.555.0142', '14155550142', '4155550142', '1-415-555-0142',
                       '(415)555-0142', '415-5550142', '020 7946 0958', '06 12 34 56 78', '98765 43210',
                       '4242424242424242'):
            with self.subTest(number=number):
                text = ops_log.scrub(f'calling {number} now')
                self.assertEqual(text, 'calling <number> now')
                self.assertNotIn('0142', text)

    def test_ids_dates_times_and_small_numbers_stay(self):
        text = 'call-0123456789abcdef mtg-46922bf7b7844557 at 2026-12-17T00:21:20Z, 120 seconds, 404'
        self.assertEqual(ops_log.scrub(text), text)
        for kept in ('connect to 10.128.0.5:18100 failed', 'at 2026-12-17 00:21:20.123456 (version 0.3.20)',
                     'acct_0123456789ab took 1500 ms',
                     'File "/usr/local/lib/python3.12/site-packages/aiohttp/web_urldispatcher.py", line 1234',
                     'payment cs_live_a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9T0u1V2w3X4y5Z6 not credited'):
            with self.subTest(text=kept):
                self.assertEqual(ops_log.scrub(kept), kept)

    def test_keys_and_links_without_a_scheme_are_taken_out(self):
        text = ops_log.scrub('key sk-proj-abcdefghijklmnop sk_live_0123456789abcdef whsec_abcdefghij '
                             'smo_at_abcdefghijkl Bearer abc.def ' + 'A1b2' * 12 + ' at zoom.us/j/81234567890?pwd=Ab12 '
                             'and wss://user:secret@api.example.com/v1?token=x and /v1/contacts/+14155550142')
        self.assertEqual(text, 'key [redacted] [redacted] [redacted] [redacted] [redacted] [redacted] at zoom.us/… '
                               'and wss://api.example.com/… and /v1/contacts/<number>')

    def test_emails_and_links_are_cut(self):
        text = ops_log.scrub('host kim@example.com shared https://us05web.zoom.us/j/81234567890?pwd=abc '
                             'and wss://api.openai.com/v1/live?token=x')
        self.assertEqual(text, 'host <email> shared https://us05web.zoom.us/… and wss://api.openai.com/…')
        self.assertNotIn('pwd', text)
        self.assertNotIn('8123', text)

    def test_one_line_and_bounded(self):
        self.assertEqual(ops_log.scrub('a\n  b\tc'), 'a b c')
        long = ops_log.scrub('word ' * 300)
        self.assertEqual(len(long), ops_log.TEXT_LIMIT)
        self.assertTrue(long.endswith('…'))
        self.assertIsNone(ops_log.scrub(None))

    def test_numbers_beside_dates_hyphens_and_letters(self):
        for text, kept in (
                ('2026-12-20 415-555-0142', '2026-12-20 <number>'),
                ('from 2026-12-20 to (2026-12-21) 4155550142.', 'from 2026-12-20 to (2026-12-21) <number>.'),
                ('415-555-0142-415-555-0143', '<number>'),
                ('415.555.0142 415.555.0143 415.555.0144 415.555.0145', '<number>'),
                ('4155550142 99abc', '<number> 99abc'),
                ('10.128.0.5 and 4155550142abc', '10.128.0.5 and 4155550142abc')):
            with self.subTest(text=text):
                self.assertEqual(ops_log.scrub(text), kept)

    def test_any_text_is_cleaned_quickly(self):
        # A refused brief's error repeats what the client sent, and the daemon cleans it on the loop
        # that carries every call's sound: 40 KB of "a.a.a." took twelve seconds.
        for unit in ('a.', 'a', 'a-', 'a@', 'a@a.', 'a://', '(1-', '1-', '1 ', '1(', 'a.\n', 'bearer '):
            with self.subTest(unit=unit):
                text = (unit * 262144)[:262144]
                began = time.perf_counter()
                ops_log.scrub(text)
                try:
                    raise ValueError(text)
                except ValueError:
                    self.assertLessEqual(len(ops_log.traceback_text(sys.exc_info())), ops_log.TRACEBACK_LIMIT)
                self.assertLess(time.perf_counter() - began, 1)

    def test_a_long_text_is_read_up_to_a_whole_word(self):
        text = 'https://zoom.us/' + 'j' * (ops_log.READ_LIMIT - 30) + ' sk-abcdefghijklmnopqrstuvwxyz'
        self.assertEqual(ops_log.scrub(text), 'https://zoom.us/…')

    def test_clean_reaches_into_short_structures(self):
        cleaned = ops_log.clean({'page': {'title': 'Call +14155550142', 'buttons': ['Join', 'kim@x.io']},
                                 'count': 3, 'ok': True, 'none': None})
        self.assertEqual(cleaned, {'page': {'title': 'Call <number>', 'buttons': ['Join', '<email>']},
                                   'count': 3, 'ok': True, 'none': None})
        self.assertEqual(len(ops_log.clean(list(range(100)))), 20)


class FormatTests(unittest.TestCase):
    def setUp(self):
        self.stream = io.StringIO()
        self.handler = ops_log.configure({'SMITLINE_LOG_FORMAT': 'json'}, stream=self.stream)
        self.log = logging.getLogger('smitline.test')

    def tearDown(self):
        logging.getLogger().removeHandler(self.handler)

    def lines(self):
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]

    def test_json_lines_carry_severity_message_and_scrubbed_fields(self):
        ops_log.event(self.log, logging.WARNING, 'call failed to +14155550142',
                      callId='call-0123456789abcdef', reason='no answer from +1 415 555 0142', skipped=None)
        [line] = self.lines()
        self.assertEqual(line['severity'], 'WARNING')
        self.assertEqual(line['message'], 'call failed to <number>')
        self.assertEqual(line['logger'], 'smitline.test')
        self.assertEqual(line['callId'], 'call-0123456789abcdef')
        self.assertEqual(line['reason'], 'no answer from <number>')
        self.assertNotIn('skipped', line)
        self.assertTrue(line['time'].endswith('Z'))

    def test_a_traceback_goes_into_the_message_scrubbed_and_indented(self):
        try:
            raise RuntimeError('could not dial +14155550142')
        except RuntimeError:
            ops_log.event(self.log, logging.ERROR, 'call stopped', exc_info=True, callId='call-1')
        [line] = self.lines()
        self.assertEqual(line['severity'], 'ERROR')
        self.assertTrue(line['message'].startswith('call stopped\nTraceback (most recent call last):'))
        self.assertIn('\n  File ', line['message'])
        self.assertIn('RuntimeError: could not dial <number>', line['message'])
        self.assertNotIn('555', line['message'])

    def test_a_librarys_own_line_is_scrubbed_too(self):
        logging.getLogger('asyncio').error('Task exception was never retrieved: dial +14155550142 failed')
        [line] = self.lines()
        self.assertEqual(line['message'], 'Task exception was never retrieved: dial <number> failed')
        stream = io.StringIO()
        handler = ops_log.configure({}, stream=stream)
        try:
            logging.getLogger('asyncio').error('again for +14155550142', exc_info=False)
            self.assertIn('again for <number>', stream.getvalue())
            self.assertNotIn('4155550142', stream.getvalue())
        finally:
            logging.getLogger().removeHandler(handler)
            self.handler = ops_log.configure({'SMITLINE_LOG_FORMAT': 'json'}, stream=self.stream)

    def test_a_line_names_the_function_that_logged_it(self):
        with self.assertLogs('smitline.test', 'INFO') as logs:
            ops_log.event(self.log, logging.INFO, 'here')
        self.assertEqual(logs.records[0].funcName, 'test_a_line_names_the_function_that_logged_it')

    def test_http_clients_say_only_their_warnings(self):
        for name in ('aiohttp.access', 'httpx', 'httpcore', 'openai'):
            self.assertEqual(logging.getLogger(name).level, logging.WARNING, name)

    def test_configure_twice_keeps_one_handler_and_text_is_the_default(self):
        stream = io.StringIO()
        handler = ops_log.configure({}, stream=stream)
        try:
            ours = [h for h in logging.getLogger().handlers if getattr(h, 'smitline_ops', False)]
            self.assertEqual(ours, [handler])
            ops_log.event(self.log, logging.INFO, 'call finished', callId='call-1', seconds=42)
            self.assertRegex(stream.getvalue(),
                             r'INFO smitline\.test: call finished callId="call-1" seconds=42\n$')
            self.assertEqual(self.stream.getvalue(), '')
        finally:
            logging.getLogger().removeHandler(handler)
            self.handler = ops_log.configure({'SMITLINE_LOG_FORMAT': 'json'}, stream=self.stream)

    def test_level_comes_from_the_environment(self):
        handler = ops_log.configure({'SMITLINE_LOG_LEVEL': 'warning'}, stream=io.StringIO())
        try:
            self.assertEqual(logging.getLogger().level, logging.WARNING)
            ops_log.configure({'SMITLINE_LOG_LEVEL': 'chatty'}, stream=io.StringIO())
            self.assertEqual(logging.getLogger().level, logging.INFO)
        finally:
            for h in list(logging.getLogger().handlers):
                if getattr(h, 'smitline_ops', False):
                    logging.getLogger().removeHandler(h)
            self.handler = ops_log.configure({'SMITLINE_LOG_FORMAT': 'json'}, stream=self.stream)


class CallLogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.h = ServiceHarness(self.temp.name)

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    def fields(self, logs, message):
        return [ops_log.fields_of(record) for record in logs.records if record.getMessage() == message]

    async def test_a_refused_call_is_logged_with_its_code_and_never_its_brief(self):
        with self.assertLogs('smitline.calls', 'INFO') as logs:
            with self.assertRaises(Exception):
                await self.h.service.create(brief(objective=''))
        [refused] = self.fields(logs, 'call refused')
        self.assertEqual(refused['channel'], 'phone')
        self.assertIn('code', refused)
        self.assertNotIn('4155550142', json.dumps(refused))
        self.assertNotIn('Book a table', json.dumps(refused))

    async def test_a_brief_with_huge_field_names_is_refused_in_a_few_words(self):
        for extra, said in (({'a.' * 100000: 1}, 'a.a.'), ({f'field{n}': n for n in range(9000)}, 'and 8990 more')):
            with self.subTest(fields=len(extra)), self.assertLogs('smitline', 'INFO') as logs:
                began = time.perf_counter()
                with self.assertRaises(ValueError) as refused:
                    await self.h.service.create({**brief(), **extra})
                self.assertLess(time.perf_counter() - began, 1)
                self.assertIn(said, str(refused.exception))
                self.assertLess(len(str(refused.exception)), 800)
            self.assertEqual(len(self.fields(logs, 'call refused')), 1)

    async def test_a_channel_that_is_not_text_is_refused_as_before_not_a_crash(self):
        for channel in (['phone'], {'kind': 'phone'}):
            with self.subTest(channel=channel), self.assertLogs('smitline.calls', 'INFO') as logs:
                with self.assertRaises(ValueError):
                    await self.h.service.create(brief(channel=channel))
            [refused] = self.fields(logs, 'call refused')
            self.assertNotIn('channel', refused)

    async def test_a_log_line_that_fails_never_stops_the_usage(self):
        import call_service
        original = call_service.log_finished

        def broken(_record):
            raise RuntimeError('log broke')
        call_service.log_finished = broken
        try:
            recorded = []
            self.h.hooks.record_usage = lambda owner, call, usage: recorded.append(call['id'])
            record = await self.h.service.create(brief())
            await asyncio.sleep(0)
            self.h.line.proceed.set()
            await self.h.service.wait(record['id'], timeout=5, owner='local')
            for _ in range(50):
                if recorded:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(recorded, [record['id']])
        finally:
            call_service.log_finished = original

    async def test_every_finished_call_is_one_line_with_its_shape(self):
        with self.assertLogs('smitline.calls', 'INFO') as logs:
            record = await self.h.service.create(brief())
            await asyncio.sleep(0)
            self.h.line.proceed.set()
            await self.h.service.wait(record['id'], timeout=5, owner='local')
            await asyncio.sleep(0.05)
        [finished] = self.fields(logs, 'call finished')
        self.assertEqual({key: finished[key] for key in ('callId', 'channel', 'status', 'endReason', 'seconds')},
                         {'callId': record['id'], 'channel': 'phone', 'status': 'completed',
                          'endReason': 'hangup', 'seconds': 45})
        self.assertEqual(finished['outcome'], 'achieved')
        self.assertTrue(all(r.levelno == logging.INFO for r in logs.records))
        self.assertNotIn('4155550142', json.dumps(finished))

    async def test_an_unexpected_error_is_logged_with_its_traceback_and_the_call_fails(self):
        self.h.line.fail = RuntimeError('dial failed for +14155550142')
        with self.assertLogs('smitline.calls', 'INFO') as logs:
            record = await self.h.service.create(brief())
            done = await self.h.service.wait(record['id'], timeout=5, owner='local')
            await asyncio.sleep(0.05)
        self.assertEqual(done['status'], 'failed')
        [stopped] = [r for r in logs.records if r.getMessage() == 'call stopped by an unexpected error']
        self.assertEqual(stopped.levelno, logging.ERROR)
        self.assertIsNotNone(stopped.exc_info)
        [failed] = [r for r in logs.records if r.getMessage() == 'call failed']
        self.assertEqual(failed.levelno, logging.WARNING)
        self.assertNotIn('4155550142', ops_log.fields_of(failed)['error'])
        self.assertIn('<number>', ops_log.fields_of(failed)['error'])


class PhoneProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeLive.instances = []
        self.temp = tempfile.TemporaryDirectory()
        self.h = PhoneHarness(self.temp.name)
        self.h.line.connect_timeout = 0.1

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def silent_call(self):
        with self.assertLogs('smitline.phone', 'WARNING') as logs:
            record, _session = await self.h.dial()
            done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        [line] = [r for r in logs.records if r.getMessage() == 'no call status from the phone provider']
        events = [e['data'] for e in self.h.service.events(record['id']) if e['type'] == 'call.provider_status']
        return done, ops_log.fields_of(line), events

    async def test_a_call_the_provider_failed_says_so_rather_than_blaming_the_address(self):
        # 2026-12-17: SignalWire failed a call and sent no status; the error said "Twilio sent no
        # call status; check that the public address works".
        self.h.twilio.remote_status = 'failed'
        done, line, events = await self.silent_call()
        self.assertEqual((done['status'], done['endReason']), ('failed', 'error'))
        self.assertIn('phone provider could not place the call', done['error'])
        self.assertNotIn('Twilio', done['error'])
        self.assertNotIn('public address', done['error'])
        self.assertEqual(line['providerStatus'], 'failed')
        self.assertEqual(events, [{'status': 'failed'}])

    async def test_a_call_still_ringing_when_it_should_have_connected_is_canceled(self):
        self.h.twilio.remote_status = 'ringing'
        done, line, events = await self.silent_call()
        self.assertEqual(done['status'], 'failed')
        self.assertIn('still had the call as ringing', done['error'])
        self.assertIn(('CA123', {'status': 'canceled'}), self.h.twilio.updates)
        self.assertEqual(events, [{'status': 'ringing'}])

    async def test_a_provider_that_cannot_be_asked_points_at_the_public_address(self):
        async def broken(_sid):
            raise ConnectionError('down')
        self.h.twilio.get_call = broken
        done, line, events = await self.silent_call()
        self.assertIn('asking it failed', done['error'])
        self.assertEqual(line['askFailed'], 'ConnectionError')
        self.assertEqual(events, [{'status': 'unknown'}])

    async def test_answered_but_never_streamed_keeps_its_meaning(self):
        self.h.twilio.remote_status = 'in-progress'
        done, line, _events = await self.silent_call()
        self.assertIn('could not reach the phone gateway', done['error'])
        self.assertEqual(line['providerStatus'], 'in-progress')


class NoSleep:
    async def __call__(self, _seconds):
        await asyncio.sleep(0)


class ProblemDaemon(FakeDaemon):
    def __init__(self, problem, states):
        super().__init__()
        self.states = states
        self.problem = problem
        self.forgotten = []

    def meeting_problem(self, meeting_id):
        return dict(self.problem) if self.problem else None

    def forget_captions(self, meeting_id):
        self.forgotten.append(meeting_id)


class MeetingProblemTests(unittest.IsolatedAsyncioTestCase):
    async def run_meeting(self, daemon):
        with tempfile.TemporaryDirectory() as temp:
            ticks = iter(range(0, 10000, 5))
            line = MeetingLine(daemon, sleep=NoSleep(), monotonic=lambda: next(ticks))
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            events = [e['data'] for e in h.service.events(record['id']) if e['type'] == 'call.meeting_problem']
            await h.service.shutdown()
            return done, events

    async def test_a_meeting_that_never_got_in_fails_and_says_why(self):
        # 2026-12-05: a Zoom join stopped at needs_attention after 11 s, and the call only said
        # the meeting ended, not reached; the reason went with the meeting's machine.
        daemon = ProblemDaemon({'stage': 'needs_attention', 'platform': 'zoom',
                                'error': 'JoinFormMissing: Zoom never showed its join form in 120 seconds'},
                               ['joining', 'joining', 'ended'])
        done, events = await self.run_meeting(daemon)
        self.assertEqual((done['status'], done['endReason']), ('failed', 'error'))
        self.assertEqual(done['error'], 'Smitline could not join the meeting: JoinFormMissing: Zoom '
                                        'never showed its join form in 120 seconds.')
        self.assertEqual(done['usage']['voiceSeconds'], 0)
        self.assertEqual(events, [{'stage': 'needs_attention', 'platform': 'zoom',
                                   'error': 'JoinFormMissing: Zoom never showed its join form in 120 seconds'}])
        self.assertEqual(daemon.forgotten, ['mtg-1'])

    async def test_a_meeting_nobody_let_smitline_into_ends_as_before(self):
        # The host never admitted it (Zoom's waiting room), or nobody joined its room: like a call
        # nobody answered, not Smitline failing.
        for error in ('RuntimeError: Zoom admission timed out or was stopped',
                      'RuntimeError: Nobody joined the Daily room in time, or it was stopped'):
            with self.subTest(error=error):
                daemon = ProblemDaemon({'stage': 'needs_attention', 'admissionState': 'waiting_for_admission',
                                        'error': error}, ['joining', 'joining', 'ended'])
                done, events = await self.run_meeting(daemon)
                self.assertEqual((done['status'], done['endReason']), ('completed', 'meeting_ended'))
                self.assertEqual(len(events), 1)

    async def test_a_failure_after_being_let_in_is_smitlines(self):
        daemon = ProblemDaemon({'stage': 'needs_attention', 'admissionState': 'admitted',
                                'error': 'RuntimeError: Zoom computer audio could not be enabled'},
                               ['joining', 'joining', 'ended'])
        done, _events = await self.run_meeting(daemon)
        self.assertEqual((done['status'], done['endReason']), ('failed', 'error'))

    async def test_a_sign_in_the_platform_asked_for_keeps_its_own_explanation(self):
        daemon = ProblemDaemon({'stage': 'authentication_required', 'joinRefused': 'sign_in'},
                               ['joining', 'joining', 'ended'])
        done, events = await self.run_meeting(daemon)
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(done['endReason'], 'meeting_ended')
        self.assertEqual(events, [{'stage': 'authentication_required'}])

    async def test_a_problem_after_the_meeting_went_live_does_not_fail_the_call(self):
        daemon = ProblemDaemon({'stage': 'needs_attention', 'error': 'background task failed'},
                               ['joining', 'live', 'live', 'ended'])
        done, events = await self.run_meeting(daemon)
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(len(events), 1)

    async def test_a_meeting_without_a_problem_is_unchanged(self):
        done, events = await self.run_meeting(ProblemDaemon(None, ['joining', 'live', 'live', 'ended']))
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(events, [])

    def test_the_error_names_the_stage_when_there_is_no_detail(self):
        self.assertEqual(not_joined_error({'stage': 'container_exited'}),
                         'Smitline could not join the meeting: its meeting machine stopped before it got in.')
        self.assertEqual(not_joined_error({'stage': 'api_error', 'error': 'x'}),
                         'Smitline could not join the meeting: the voice service refused to start.')
        self.assertEqual(not_joined_error({'stage': 'needs_attention'}),
                         'Smitline could not join the meeting: joining failed.')


class SupervisorProblemTests(unittest.TestCase):
    def test_a_meeting_that_stopped_early_is_logged_and_kept_for_its_call(self):
        from meeting_supervisor import ProductionMeetingSupervisor
        noted = []
        fake = SimpleNamespace(daemon=SimpleNamespace(note_problem=lambda mid, problem: noted.append((mid, problem))))
        health = {'stage': 'needs_attention', 'platform': 'zoom', 'admissionState': 'pending',
                  'error': 'RuntimeError: Zoom admission timed out or was stopped at https://zoom.us/wc/join/81234567890?pwd=x',
                  'joinPage': {'place': 'us05web.zoom.us/wc/join/…', 'buttons': ['Launch Meeting']},
                  'captions': [{'seq': 0, 'speaker': 'meeting', 'text': 'never logged'}]}
        with self.assertLogs('smitline.meetings', 'WARNING') as logs:
            ProductionMeetingSupervisor._note_problem(fake, SimpleNamespace(id='mtg-1', owner='acct_1'), health)
        [line] = logs.records
        fields = ops_log.fields_of(line)
        self.assertEqual(line.getMessage(), 'meeting stopped before it finished')
        self.assertEqual(fields['meetingId'], 'mtg-1')
        self.assertEqual(fields['stage'], 'needs_attention')
        self.assertEqual(fields['joinPage']['buttons'], ['Launch Meeting'])
        self.assertNotIn('pwd', fields['error'])
        self.assertNotIn('81234567890', json.dumps(fields))
        self.assertNotIn('captions', fields)
        self.assertNotIn('never logged', json.dumps(fields))
        self.assertEqual(noted[0][0], 'mtg-1')
        self.assertEqual(noted[0][1]['stage'], 'needs_attention')


    def test_a_meeting_that_cannot_hear_smitline_is_logged_once(self):
        import meeting_supervisor
        note = meeting_supervisor.ProductionMeetingSupervisor._note_silence
        session, silent, now = SimpleNamespace(id='mtg-1', owner='acct_1'), {}, [100.0]
        # As /health has it a moment after the microphone did not open: what the page shows is muted.
        blocked = {'stage': 'live', 'microphoneState': 'muted', 'microphoneUnavailable': True, 'platform': 'zoom',
                   'error': 'Microphone unavailable. Check the meeting microphone permissions.'}
        host_muted = {'stage': 'live', 'microphoneState': 'muted', 'platform': 'zoom',
                      'error': 'The meeting microphone was muted. Smitline will not override it.'}
        with mock.patch.object(meeting_supervisor, 'time', SimpleNamespace(monotonic=lambda: now[0])), \
                self.assertLogs('smitline.meetings', 'WARNING') as logs:
            for health, seconds in ((dict(blocked, stage='connecting_audio'), 60), (blocked, 10),
                                    ({'stage': 'live', 'microphoneState': 'open'}, 1),   # it opened: start anew
                                    (host_muted, 60), (blocked, 10), (blocked, 4), (blocked, 1),
                                    (blocked, 60), (blocked, 60)):
                note(None, session, health, silent)
                now[0] += seconds
        [line] = logs.records
        self.assertEqual(line.getMessage(), 'nobody in the meeting can hear Smitline')
        fields = ops_log.fields_of(line)
        self.assertEqual((fields['meetingId'], fields['owner'], fields['platform']), ('mtg-1', 'acct_1', 'zoom'))


class DaemonProblemTests(unittest.TestCase):
    def test_a_problem_is_kept_until_the_call_forgets_the_meeting(self):
        from runtime_daemon import RuntimeDaemon
        with tempfile.TemporaryDirectory() as temp:
            daemon = RuntimeDaemon(temp)
            self.assertIsNone(daemon.meeting_problem('mtg-1'))
            daemon.note_problem('mtg-1', {'stage': 'needs_attention'})
            daemon.note_problem('mtg-2', 'not a mapping')
            self.assertEqual(daemon.meeting_problem('mtg-1'), {'stage': 'needs_attention'})
            self.assertIsNone(daemon.meeting_problem('mtg-2'))
            daemon.forget_captions('mtg-1')
            self.assertIsNone(daemon.meeting_problem('mtg-1'))


class FakeButton:
    def __init__(self, label, visible=True):
        self.label, self.visible = label, visible

    async def is_visible(self):
        return self.visible

    async def get_attribute(self, _name):
        return None

    async def inner_text(self):
        return self.label


class FakeLocator:
    def __init__(self, items):
        self.items = items

    async def all(self):
        return self.items


class FakePage:
    def __init__(self, url='https://us05web.zoom.us/wc/join/81234567890?pwd=secret', title='Zoom',
                 buttons=('Launch Meeting', 'Join from your browser', 'Call +1 415 555 0142', 'hidden',
                          'Google Account: Kim Lee (kim@example.com)', 'Present abc-defg-hij'),
                 frames=('https://us05web.zoom.us/wc/join/81234567890', 'https://www.google.com/recaptcha/api2/anchor?k=1')):
        self.url = url
        self._title = title
        self.frames = [SimpleNamespace(url=url)] + [SimpleNamespace(url=f) for f in frames]
        self._buttons = [FakeButton(b, visible=b != 'hidden') for b in buttons]
        self.fields = [FakeButton('', visible=True), FakeButton('', visible=False)]

    async def title(self):
        return self._title

    def get_by_role(self, role):
        return FakeLocator(self._buttons)

    def locator(self, _selector):
        return FakeLocator(self.fields)


class JoinDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def test_a_place_keeps_host_and_the_paths_fixed_words_only(self):
        self.assertEqual(page_place('https://us05web.zoom.us/wc/join/81234567890?pwd=abc'), 'us05web.zoom.us/wc/join/…')
        self.assertEqual(page_place('https://app.zoom.us/wc/8a7b6c5d4e/join'), 'app.zoom.us/wc/…/join')
        self.assertEqual(page_place('https://zoom.us/my/samlee'), 'zoom.us/my/…')
        self.assertEqual(page_place('https://meet.google.com/abc-defg-hij'), 'meet.google.com/…')
        self.assertEqual(page_place('https://teams.microsoft.com/l/meetup-join/19%3ameeting_ZjE0%40thread.v2/0'
                                    '?context=x'), 'teams.microsoft.com/l/meetup-join/…/…')
        self.assertIsNone(page_place(''))

    async def test_a_page_is_described_by_its_shape_only(self):
        shown = await describe_page(FakePage(title='Meet – Board review with Kim'))
        self.assertEqual(shown['place'], 'us05web.zoom.us/wc/join/…')
        self.assertNotIn('title', shown)   # Meet and Zoom put the meeting's name in it
        self.assertEqual(shown['buttons'], ['Launch Meeting', 'Join from your browser', 'Call <number>', 'Present …'])
        self.assertNotIn('Kim', json.dumps(shown))
        # A frame on the same page is listed too: a join form inside one is invisible to the page.
        self.assertEqual(shown['frames'], ['us05web.zoom.us/wc/join/…', 'www.google.com/recaptcha/api2/anchor'])
        self.assertEqual(shown['textFields'], 1)
        self.assertNotIn('secret', json.dumps(shown))
        self.assertNotIn('8123', json.dumps(shown))

    async def test_a_page_that_cannot_be_read_is_noted_as_such(self):
        class Broken(FakePage):
            def get_by_role(self, role):
                raise RuntimeError('target closed')
        self.assertEqual(await describe_page(Broken()), {'unreadable': 'RuntimeError'})

        class Slow(FakePage):
            def get_by_role(self, role):
                return SlowLocator()

        class SlowLocator:
            async def all(self):
                await asyncio.sleep(10)
        self.assertEqual(await describe_page(Slow(), timeout=0.01), {'unreadable': 'TimeoutError'})

    async def test_the_watch_notes_the_page_until_cancelled(self):
        state, notes = {'stage': 'opening_meeting'}, []
        watch = asyncio.create_task(watch_join(FakePage(), state, lambda kind, **data: notes.append((kind, data)),
                                               every=0))
        while len(notes) < 2:
            await asyncio.sleep(0.01)
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)
        self.assertEqual(notes[0][0], 'join_waiting')
        self.assertEqual(notes[0][1]['stage'], 'opening_meeting')
        self.assertEqual(state['joinPage']['place'], 'us05web.zoom.us/wc/join/…')


if __name__ == '__main__':
    unittest.main()
