import asyncio
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

from api_tokens import ApiTokenStore
from call_brief import CallBrief
from call_hooks import CallRefused, DefaultCallHooks
from call_service import CallError, CallService
from call_store import CallStore, new_call_id
from meeting_line import MeetingLine, meeting_payload
from runtime_daemon import create_app, require_server_bind


ZOOM = 'https://us05web.zoom.us/j/123456789?pwd=abc'


def brief(**overrides):
    payload = {'channel': 'phone', 'to': '+14155550142', 'onBehalfOf': 'Robin',
               'objective': 'Book a table for 4 at 7pm'}
    payload.update(overrides)
    return payload


class FakeLine:
    channel = 'phone'

    def __init__(self):
        self.contexts = {}
        self.instructions = []
        self.proceed = asyncio.Event()
        self.script = [('ringing', None), ('in_progress', None)]
        self.transcript = [('agent', "Hi, I'm an AI assistant calling on behalf of Robin."),
                           ('other', 'Sure, 7pm is booked.')]
        self.end_reason = 'hangup'
        self.fail = None

    def ready(self, hooks, owner, brief):
        hooks.credentials(owner, 'openai')

    async def start(self, ctx):
        self.contexts[ctx.call_id] = ctx
        if self.fail:
            raise self.fail
        ctx.set_status('connecting')
        ctx.link(providerCallSid='CA123')
        for status, _ in self.script:
            ctx.set_status(status)
        for speaker, text in self.transcript:
            ctx.add_transcript(speaker, text)
        await self.proceed.wait()
        await ctx.finish(self.end_reason, usage={'voiceSeconds': 42, 'phoneSeconds': 45})

    async def instruct(self, call_id, text):
        self.instructions.append((call_id, text))
        return True

    async def end(self, call_id):
        self.proceed.set()
        return True


class FakeSummarizer:
    def __init__(self):
        self.calls = 0
        self.facts = None

    async def summarize(self, brief, transcript, *, duration_seconds=0, facts=()):
        self.calls += 1
        self.facts = list(facts)
        return {'outcome': 'achieved', 'summary': 'Booked.', 'details': [], 'decisions': [],
                'actionItems': [], 'openQuestions': [], 'transcript': transcript,
                'durationSeconds': duration_seconds, 'source': 'summary_model',
                'summaryTokens': {'input': 10, 'output': 5}}


class RecordingNotifier:
    def __init__(self):
        self.calls = []

    async def deliver(self, call):
        self.calls.append(call)
        return {'delivered': True, 'attempts': 1, 'status': 200}


# 11 AM in San Francisco, where the test number rings: inside calling hours.
DAYTIME = lambda: datetime(2026, 9, 30, 18, 0, tzinfo=timezone.utc)


class ServiceHarness:
    def __init__(self, temp, environ=None, lines=None):
        self.store = CallStore(Path(temp) / 'calls')
        self.notifier = RecordingNotifier()
        self.hooks = DefaultCallHooks(environ=environ if environ is not None else
                                      {'OPENAI_API_KEY': 'sk-test'},
                                      store=self.store, notifier=self.notifier, clock=DAYTIME)
        self.line = FakeLine()
        self.summarizer = FakeSummarizer()
        self.service = CallService(self.store, hooks=self.hooks,
                                   lines=lines if lines is not None else {'phone': self.line},
                                   summarizer_factory=lambda owner: self.summarizer, environ={},
                                   shutdown_grace=0.2)


class CallServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.h = ServiceHarness(self.temp.name)

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def test_full_lifecycle(self):
        record = await self.h.service.create(brief(notify={'webhookUrl': 'https://example.com/h'}))
        self.assertEqual(record['status'], 'queued')
        await asyncio.sleep(0)
        waiting = await self.h.service.wait(record['id'], timeout=0.05, owner='local')
        self.assertEqual(waiting['status'], 'in_progress')
        self.assertIsNotNone(waiting['answeredAt'])
        self.assertEqual(waiting['line'], {'providerCallSid': 'CA123'})
        self.h.line.proceed.set()
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(done['endReason'], 'hangup')
        self.assertEqual(done['result']['outcome'], 'achieved')
        self.assertEqual(done['usage'], {'voiceSeconds': 42, 'phoneSeconds': 45,
                                         'summaryTokens': {'input': 10, 'output': 5}})
        types = [event['type'] for event in self.h.service.events(record['id'])]
        self.assertEqual(types[0], 'call.created')
        self.assertIn('call.transcript', types)
        self.assertIn('call.result', types)
        self.assertEqual(types[-1], 'call.webhook')
        self.assertEqual(self.h.notifier.calls[0]['status'], 'completed')
        usage = (Path(self.temp.name) / 'calls' / 'usage.jsonl').read_text()
        self.assertIn(record['id'], usage)

    async def test_the_version_rises_with_every_change_and_never_falls(self):
        self.h.line.script = []
        self.h.line.transcript = []
        record = await self.h.service.create(brief())
        call_id = record['id']
        await asyncio.sleep(0)
        context = self.h.line.contexts[call_id]
        seen = [record['version'], self.h.service.get(call_id, owner='local')['version']]
        context.set_status('ringing')
        seen.append(self.h.service.get(call_id, owner='local')['version'])
        context.add_transcript('other', 'Hello?')
        seen.append(self.h.service.get(call_id, owner='local')['version'])
        context.set_status('connecting')  # an older status changes nothing
        seen.append(self.h.service.get(call_id, owner='local')['version'])
        self.assertEqual(seen[-1], seen[-2])
        context.set_status('in_progress')
        listed = self.h.service.list(owner='local')[0]['version']
        waited = (await self.h.service.wait(call_id, timeout=0, owner='local', since=''))['version']
        self.assertEqual(listed, waited)
        seen.append(waited)
        self.h.line.proceed.set()
        done = await self.h.service.wait(call_id, timeout=5, owner='local')
        seen.append(done['version'])
        self.assertTrue(all(isinstance(version, int) for version in seen))
        self.assertLess(seen[1], seen[2])  # ringing
        self.assertLess(seen[2], seen[3])  # a transcript line
        self.assertEqual(seen, sorted(seen))
        self.assertLess(seen[-2], seen[-1])  # the result
        await asyncio.sleep(0.05)  # the webhook's event comes after the end
        now = self.h.service.get(call_id, owner='local')['version']
        self.assertGreaterEqual(now, done['version'])
        # The version is read from what is on disk: a restarted daemon reads the same one.
        self.assertEqual(CallStore(Path(self.temp.name) / 'calls').get(call_id)['version'], now)

    async def test_no_conversation_skips_summary(self):
        self.h.line.transcript = []
        self.h.line.end_reason = 'no_answer'
        self.h.line.proceed.set()
        record = await self.h.service.create(brief())
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['result']['outcome'], 'not_reached')
        self.assertEqual(self.h.summarizer.calls, 0)

    async def test_line_failure_marks_failed(self):
        self.h.line.fail = RuntimeError('dial failed')
        record = await self.h.service.create(brief())
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['status'], 'failed')
        self.assertIn('dial failed', done['error'])

    async def test_instruct_and_end(self):
        record = await self.h.service.create(brief())
        await asyncio.sleep(0)
        self.assertEqual(await self.h.service.instruct(record['id'], 'Ask about parking.', owner='local'),
                         {'delivered': True})
        await self.h.service.end(record['id'], owner='local')
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(done['status'], 'completed')
        with self.assertRaises(CallError):
            await self.h.service.instruct(record['id'], 'too late', owner='local')

    async def test_refusals(self):
        with self.assertRaises(CallError) as caught:
            await self.h.service.create(brief(channel='meeting', to=ZOOM))
        self.assertEqual(caught.exception.code, 'channel_unavailable')
        missing = ServiceHarness(self.temp.name + '-2', environ={})
        with self.assertRaises(CallError) as caught:
            await missing.service.create(brief())
        self.assertEqual((caught.exception.status, caught.exception.code), (503, 'not_configured'))
        self.assertEqual(caught.exception.details['missing'], ['OPENAI_API_KEY'])

        class Refusing(DefaultCallHooks):
            def precheck(self, owner, brief):
                raise CallRefused('insufficient_credit', 'Add credits to call.')
        self.h.service.hooks = Refusing(environ={'OPENAI_API_KEY': 'k'})
        with self.assertRaises(CallError) as caught:
            await self.h.service.create(brief())
        self.assertEqual((caught.exception.status, caught.exception.code), (403, 'insufficient_credit'))

    async def test_check_reports_problems(self):
        self.assertEqual((await self.h.service.check(brief()))['ok'], True)
        report = await self.h.service.check(brief(channel='meeting', to=ZOOM))
        self.assertFalse(report['ok'])
        self.assertIn('not available', report['problems'][0])
        self.h.service.hooks = DefaultCallHooks(environ={'OPENAI_API_KEY': 'k',
                                                         'SMITLINE_ALLOWED_CALLING_CODES': '44'})
        blocked = await self.h.service.check(brief())
        self.assertFalse(blocked['ok'])
        self.assertIn('SMITLINE_ALLOWED_CALLING_CODES', blocked['problems'][0])

    async def test_check_runs_the_lines_preflight_only_for_an_acceptable_brief(self):
        tried = []

        async def preflight(hooks, owner, call):
            tried.append(call.to)
            return 'This network blocks Cloudflare tunnels'
        self.h.line.preflight = preflight
        report = await self.h.service.check(brief())
        self.assertEqual((report['ok'], report['problems']), (False, ['This network blocks Cloudflare tunnels']))
        self.assertEqual(tried, ['+14155550142'])
        # A brief refused for another reason does not start anything.
        self.h.service.hooks = DefaultCallHooks(environ={'OPENAI_API_KEY': 'k',
                                                         'SMITLINE_ALLOWED_CALLING_CODES': '44'})
        refused = await self.h.service.check(brief())
        self.assertEqual(len(refused['problems']), 1)
        self.assertEqual(tried, ['+14155550142'])

    async def test_a_request_not_to_call_again_is_honored(self):
        summarize = self.h.summarizer.summarize

        async def asked_not_to_call(*args, **kwargs):
            return dict(await summarize(*args, **kwargs), outcome='declined', doNotCall=True)
        self.h.summarizer.summarize = asked_not_to_call
        record = await self.h.service.create(brief())
        self.h.line.proceed.set()
        done = await self.h.service.wait(record['id'], timeout=5, owner='local')
        self.assertTrue(done['result']['doNotCall'])
        self.assertIn('call.do_not_call', [e['type'] for e in self.h.service.events(record['id'])])
        listed = self.h.service.do_not_call('local')['numbers']
        self.assertEqual([(e['number'], e['callId']) for e in listed], [('+14155550142', record['id'])])
        with self.assertRaises(CallError) as caught:
            await self.h.service.create(brief())
        self.assertEqual((caught.exception.status, caught.exception.code), (403, 'do_not_call'))
        # Locked: the refusal never says how to take it off, and the API cannot.
        self.assertEqual(caught.exception.message, '+14155550142 asked on a call (on 2026-09-30) '
                         'not to be called again. Only the operator can take it off the list.')
        self.assertTrue(caught.exception.details['locked'])
        self.assertNotIn('remove', caught.exception.message)
        self.assertTrue(listed[0]['locked'])
        with self.assertRaises(CallError) as caught:
            self.h.service.update_do_not_call('local', {'remove': ['+14155550142']})
        self.assertEqual((caught.exception.status, caught.exception.code), (403, 'do_not_call_locked'))
        # A rehearsal is the owner playing the other side; it never fills the list.
        self.h.hooks.do_not_call_list('local').lift('+14155550142', reason='Agreed again', by='op')
        self.h.hooks._environ['SMITLINE_OWNER_PHONE'] = '+14155550142'
        self.h.line.proceed = asyncio.Event()
        rehearsal = await self.h.service.create(brief(rehearsal=True))
        self.h.line.proceed.set()
        await self.h.service.wait(rehearsal['id'], timeout=5, owner='local')
        self.assertEqual(self.h.service.do_not_call('local')['numbers'], [])
        with self.assertRaises(CallError) as caught:
            self.h.service.update_do_not_call('local', {'add': ['555']})
        self.assertEqual(caught.exception.code, 'invalid_request')

    async def test_statuses_never_move_backwards(self):
        record = await self.h.service.create(brief())
        await asyncio.sleep(0)
        await self.h.service.wait(record['id'], timeout=0.05, owner='local')
        self.h.service._set_status(record['id'], 'ringing')
        self.assertEqual(self.h.store.get(record['id'])['status'], 'in_progress')

    async def test_shutdown_and_restart_close_unfinished_calls(self):
        record = await self.h.service.create(brief())
        await asyncio.sleep(0)
        await self.h.service.wait(record['id'], timeout=0.05, owner='local')
        self.h.line.proceed = asyncio.Event()  # never finishes on its own
        await self.h.service.shutdown()
        done = self.h.store.get(record['id'])
        self.assertEqual(done['status'], 'failed')
        self.assertEqual(done['result']['outcome'], 'failed')
        self.assertEqual(len(done['result']['transcript']), 2)
        # A record left behind by a crashed daemon is closed at the next start.
        orphan = dict(done, id='call-00000000000000aa', status='in_progress', result=None)
        self.h.store.create(orphan)
        restarted = ServiceHarness(self.temp.name)
        self.assertEqual(restarted.service.reconcile(), ['call-00000000000000aa'])
        self.assertEqual(restarted.store.get('call-00000000000000aa')['status'], 'failed')

    def test_long_transcripts_keep_their_opening(self):
        from call_service import CallContext, TRANSCRIPT_HEAD, TRANSCRIPT_TAIL
        context = CallContext(self.h.service, 'x', None, 'local')
        context.service = type('S', (), {'_event': lambda *a, **k: None})()
        for index in range(1000):
            context.add_transcript('other', f'line {index}')
        self.assertEqual(len(context.transcript), TRANSCRIPT_HEAD + TRANSCRIPT_TAIL)
        self.assertEqual(context.transcript[0]['text'], 'line 0')
        self.assertEqual(context.transcript[-1]['text'], 'line 999')


class FakeSession(SimpleNamespace):
    pass


class FakeDaemon:
    def __init__(self):
        self.states = ['joining', 'waiting_for_admission', 'live', 'live', 'ended']
        self.created = []
        self.canceled = []
        self.handoff_tries = 0

    async def create_meeting(self, payload, owner='local'):
        self.created.append(payload)
        return FakeSession(id='mtg-1', platform='zoom', state='joining')

    async def get_meeting(self, meeting_id, owner=None):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return FakeSession(id=meeting_id, state=state)

    async def get_handoff(self, meeting_id, owner=None):
        self.handoff_tries += 1
        if self.handoff_tries < 2:
            raise RuntimeError('not ready')
        return {'summary': 'Agreed on the correction.', 'decisions': [{'text': 'Use $800,000'}],
                'actionItems': [], 'unresolvedQuestions': []}

    async def cancel_meeting(self, meeting_id):
        self.canceled.append(meeting_id)
        self.states = ['ended']


class MeetingLineTests(unittest.IsolatedAsyncioTestCase):
    async def test_voice_seconds_stop_when_the_meeting_ends(self):
        # The handoff can take a while to appear after a meeting ends; that is not meeting time.
        with tempfile.TemporaryDirectory() as temp:
            clock = [0.0]

            class Timed(FakeDaemon):
                async def get_meeting(self, meeting_id, owner=None):
                    clock[0] += 30  # each look at the meeting is 30 s after the last
                    return await super().get_meeting(meeting_id, owner)

                async def get_handoff(self, meeting_id, owner=None):
                    clock[0] += 50  # each look for its handoff takes 50 s
                    return await super().get_handoff(meeting_id, owner)
            daemon = Timed()
            daemon.states = ['joining', 'live', 'live', 'ended']

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep, monotonic=lambda: clock[0])
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            # Live from t=60 to the end at t=120: 60 s, not the 160 s until the handoff came.
            self.assertEqual(done['usage']['voiceSeconds'], 60)
            self.assertEqual(daemon.handoff_tries, 2)
            await h.service.shutdown()

    async def test_the_call_records_why_the_agent_left(self):
        with tempfile.TemporaryDirectory() as temp:
            class Left(FakeDaemon):
                async def get_handoff(self, meeting_id, owner=None):
                    handoff = await super().get_handoff(meeting_id, owner)
                    return dict(handoff, endReason='left_asked_to_leave')
            daemon = Left()
            ticks = iter(range(0, 10000, 5))

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep, monotonic=lambda: next(ticks))
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual((done['status'], done['endReason']), ('completed', 'meeting_ended'))
            left = [e['data'] for e in h.service.events(record['id']) if e['type'] == 'call.agent_left']
            self.assertEqual(left, [{'reason': 'left_asked_to_leave'}])
            await h.service.shutdown()

    async def test_a_meeting_whose_machine_never_started_fails_the_call(self):
        # A launcher plugin starts each meeting on a machine of its own, in the background. One
        # that never comes up ends the meeting (supervisor_start_failed): the call failed, rather
        # than a meeting that ended with nothing said.
        with tempfile.TemporaryDirectory() as temp:
            class NeverStarted(FakeDaemon):
                async def get_handoff(self, meeting_id, owner=None):
                    handoff = await super().get_handoff(meeting_id, owner)
                    return dict(handoff, endReason='supervisor_start_failed')
            daemon = NeverStarted()
            daemon.states = ['joining', 'joining', 'ended']
            ticks = iter(range(0, 10000, 5))

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep, monotonic=lambda: next(ticks))
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual((done['status'], done['endReason']), ('failed', 'error'))
            self.assertIn('could not be started', done['error'])
            self.assertEqual(done['usage']['voiceSeconds'], 0)
            await h.service.shutdown()

    async def test_meeting_call_follows_meeting_to_handoff(self):
        with tempfile.TemporaryDirectory() as temp:
            daemon = FakeDaemon()
            ticks = iter(range(0, 10000, 5))

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep, monotonic=lambda: next(ticks))
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM,
                                                  context='Q3 sales review'))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(done['line']['meetingId'], 'mtg-1')
            self.assertEqual(done['result']['source'], 'meeting_handoff')
            self.assertEqual(done['result']['decisions'], ['Use $800,000'])
            statuses = [e['data']['status'] for e in h.service.events(record['id'])
                        if e['type'] == 'call.status']
            self.assertEqual(statuses[:4], ['connecting', 'waiting', 'in_progress', 'summarizing'])
            payload = daemon.created[0]
            self.assertEqual(set(payload), {'meetingUrl', 'context', 'onBehalfOf', 'maxMinutes'})
            self.assertEqual(payload['onBehalfOf'], 'Robin')
            # The meeting's own time limit (the core's default for meetings, 120 minutes), which a
            # launcher plugin gives the meeting's machine its lifetime from.
            self.assertEqual(payload['maxMinutes'], 120)
            self.assertEqual(payload['context']['summary'], 'Q3 sales review')
            self.assertEqual(h.summarizer.calls, 0)
            await h.service.shutdown()

    async def test_a_meeting_with_a_transcript_is_summarized_from_it(self):
        with tempfile.TemporaryDirectory() as temp:
            daemon = FakeDaemon()
            ticks = iter(range(0, 10000, 5))
            spoken = [{'speaker': 'meeting', 'text': 'Two PRs works for me.'},
                      {'speaker': 'agent', 'text': 'Noted.'}]

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep, monotonic=lambda: next(ticks),
                               transcript=lambda meeting_id: spoken if meeting_id == 'mtg-1' else [],
                               steps=lambda meeting_id: [{'at': '2026-12-17T20:53:20.000Z', 'ms': 900,
                                                          'status': 'completed'}] if meeting_id == 'mtg-1' else [])
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(h.summarizer.calls, 1)
            self.assertEqual(done['result']['source'], 'summary_model')
            self.assertEqual(done['result']['transcript'], spoken)
            lines = [e['data']['text'] for e in h.service.events(record['id']) if e['type'] == 'call.transcript']
            self.assertEqual(lines, ['Two PRs works for me.', 'Noted.'])
            self.assertEqual(done['usage']['backendSteps'], [
                {'at': '2026-12-17T20:53:20.000Z', 'ms': 900, 'status': 'completed'}])
            await h.service.shutdown()

    async def test_a_meeting_summary_is_told_who_was_there_and_why_it_left(self):
        # The transcript has only what Smitline heard: the summarizer also gets who the meeting
        # showed (the handoff's participants) and why Smitline left (call.agent_left).
        with tempfile.TemporaryDirectory() as temp:
            class Seen(FakeDaemon):
                async def get_handoff(self, meeting_id, owner=None):
                    handoff = await super().get_handoff(meeting_id, owner)
                    return dict(handoff, endReason='left_asked_to_leave',
                                participants={'count': 2, 'names': ['Ana', 'Ben']})
            daemon = Seen()
            ticks = iter(range(0, 10000, 5))

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep, monotonic=lambda: next(ticks),
                               transcript=lambda _id: [{'speaker': 'agent', 'text': 'Hi, I am here for Robin.'}])
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(done['result']['source'], 'summary_model')
            self.assertEqual(h.summarizer.facts, [
                'Besides the assistant, up to 2 people were in the meeting at once; the meeting '
                'showed these names: Ana, Ben.',
                'The assistant left when someone in the meeting asked it to.'])
            await h.service.shutdown()

    async def test_a_phone_call_summary_gets_no_meeting_facts(self):
        with tempfile.TemporaryDirectory() as temp:
            h = ServiceHarness(temp)
            h.line.proceed.set()
            record = await h.service.create(brief())
            await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(h.summarizer.facts, [])
            await h.service.shutdown()

    async def test_a_meeting_whose_summary_fails_says_so_and_keeps_the_transcript(self):
        from call_result import SummaryUnavailable
        with tempfile.TemporaryDirectory() as temp:
            daemon = FakeDaemon()

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep,
                               transcript=lambda _meeting_id: [{'speaker': 'meeting', 'text': 'Hello?'}])
            h = ServiceHarness(temp, lines={'meeting': line})

            async def unavailable(*_args, **_kwargs):
                raise SummaryUnavailable('summary request failed (429)')
            h.summarizer.summarize = unavailable
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(done['result']['outcome'], 'failed')
            self.assertIn('no summary was produced', done['result']['summary'])
            self.assertEqual(done['result']['transcript'], [{'speaker': 'meeting', 'text': 'Hello?'}])
            await h.service.shutdown()

    async def test_ending_before_the_meeting_exists_still_stops_it(self):
        with tempfile.TemporaryDirectory() as temp:
            daemon = FakeDaemon()
            daemon.states = ['joining']
            gate = asyncio.Event()
            original = daemon.create_meeting

            async def slow_create(payload, owner='local'):
                await gate.wait()
                return await original(payload, owner=owner)
            daemon.create_meeting = slow_create

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep)
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            await asyncio.sleep(0)
            await h.service.end(record['id'], owner='local')
            self.assertEqual(h.store.get(record['id'])['status'], 'connecting')
            gate.set()
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(daemon.canceled, ['mtg-1'])
            self.assertEqual(done['endReason'], 'canceled')
            await h.service.shutdown()

    async def test_meetings_end_at_max_minutes(self):
        with tempfile.TemporaryDirectory() as temp:
            daemon = FakeDaemon()
            daemon.states = ['live']
            ticks = iter(range(0, 100000, 20))

            async def no_sleep(_seconds):
                await asyncio.sleep(0)
            line = MeetingLine(daemon, sleep=no_sleep, monotonic=lambda: next(ticks))
            h = ServiceHarness(temp, lines={'meeting': line})
            record = await h.service.create(brief(channel='meeting', to=ZOOM, maxMinutes=1))
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(daemon.canceled, ['mtg-1'])
            self.assertEqual(done['endReason'], 'max_duration')
            await h.service.shutdown()

    def test_payload_names_the_owner_and_voice(self):
        parsed = CallBrief.from_dict(brief(channel='meeting', to=ZOOM, voice='cinder'))
        payload = meeting_payload(parsed)
        self.assertEqual(payload['onBehalfOf'], 'Robin')
        self.assertEqual(payload['voice'], 'cinder')
        self.assertNotIn('agentSession', payload)
        with self.assertRaises(ValueError):
            CallBrief.from_dict(brief(channel='meeting', to=ZOOM,
                                      agentSession={'provider': 'codex', 'sessionId': 'thread-1'}))


class MeetingRestartTests(unittest.IsolatedAsyncioTestCase):
    """A daemon that stops without ending its meetings (a crash, a forced restart) leaves their
    containers running, and the next daemon's meeting supervisor adopts them. Their calls must be
    followed again: billed from when the meeting went live, and still ended at maxMinutes."""

    def harness(self, temp, states):
        self.clock = [1000.0]

        async def ten_seconds_later(_seconds):
            self.clock[0] += 10
            await asyncio.sleep(0)
        self.daemon = FakeDaemon()
        self.daemon.states = list(states)
        line = MeetingLine(self.daemon, sleep=ten_seconds_later, monotonic=lambda: self.clock[0])
        h = ServiceHarness(temp, lines={'meeting': line})
        self.usage = []
        record_usage = h.hooks.record_usage

        def counted(owner, call, usage):
            self.usage.append((call['id'], dict(usage)))
            return record_usage(owner, call, usage)
        h.hooks.record_usage = counted
        return h

    async def left_open(self, h, *, live_for=None, max_minutes=30, status='in_progress',
                        meeting_id='mtg-1'):
        """A meeting call the last daemon left open; its meeting went live live_for seconds ago."""
        parsed, _ = await h.service._brief('local', brief(channel='meeting', to=ZOOM,
                                                           maxMinutes=max_minutes))
        now = h.store.now()
        record = {'version': 1, 'id': new_call_id(), 'owner': 'local', 'channel': 'meeting',
                  'direction': 'outbound', 'status': status, 'brief': parsed.to_dict(),
                  'createdAt': now, 'updatedAt': now, 'result': None, 'usage': {},
                  'line': {'meetingId': meeting_id, 'platform': 'zoom'} if meeting_id else {}}
        if live_for is not None:
            went_live = datetime.fromisoformat(now.replace('Z', '+00:00')) - timedelta(seconds=live_for)
            record['answeredAt'] = went_live.isoformat().replace('+00:00', 'Z')
        return h.store.create(record)

    async def test_a_meeting_still_running_after_a_restart_is_billed_from_when_it_went_live(self):
        with tempfile.TemporaryDirectory() as temp:
            # running() reads the first state; the call then sees two more looks, then the end.
            h = self.harness(temp, ['live', 'live', 'live', 'ended'])
            left = await self.left_open(h, live_for=120)
            self.assertEqual(h.service.reconcile(), [])
            self.assertEqual(h.store.get(left['id'])['status'], 'in_progress')
            self.assertEqual(await h.service.resume_meetings(), [left['id']])
            done = await h.service.wait(left['id'], timeout=5, owner='local')
            self.assertEqual((done['status'], done['endReason']), ('completed', 'meeting_ended'))
            # Live 120 s before the restart and 20 s after it (two looks, 10 s apart).
            self.assertIn(done['usage']['voiceSeconds'], (140, 141))
            self.assertEqual([call_id for call_id, _ in self.usage], [left['id']])
            self.assertIn('call.resumed', [e['type'] for e in h.service.events(left['id'])])
            await h.service.shutdown()

    async def test_a_resumed_meeting_still_ends_at_max_minutes(self):
        with tempfile.TemporaryDirectory() as temp:
            h = self.harness(temp, ['live', 'live'])
            left = await self.left_open(h, live_for=31 * 60, max_minutes=30)
            h.service.reconcile()
            await h.service.resume_meetings()
            done = await h.service.wait(left['id'], timeout=5, owner='local')
            self.assertEqual(done['endReason'], 'max_duration')
            self.assertEqual(self.daemon.canceled, ['mtg-1'])
            self.assertIn('call.max_duration', [e['type'] for e in h.service.events(left['id'])])
            await h.service.shutdown()

    async def test_a_meeting_that_went_live_after_the_restart_counts_from_then(self):
        with tempfile.TemporaryDirectory() as temp:
            h = self.harness(temp, ['waiting_for_admission', 'live', 'live', 'ended'])
            left = await self.left_open(h, status='waiting')
            h.service.reconcile()
            self.assertEqual(await h.service.resume_meetings(), [left['id']])
            done = await h.service.wait(left['id'], timeout=5, owner='local')
            self.assertEqual(done['usage']['voiceSeconds'], 20)
            await h.service.shutdown()

    async def test_a_meeting_gone_after_the_restart_is_closed_as_before(self):
        with tempfile.TemporaryDirectory() as temp:
            h = self.harness(temp, ['ended'])
            left = await self.left_open(h, live_for=60)
            self.assertEqual(h.service.reconcile(), [])
            self.assertEqual(await h.service.resume_meetings(), [])
            closed = h.store.get(left['id'])
            self.assertEqual((closed['status'], closed['error']),
                             ('failed', 'The daemon stopped before the call finished.'))
            for _ in range(50):
                if self.usage:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual([call_id for call_id, _ in self.usage], [left['id']])
            self.assertEqual(await h.service.resume_meetings(), [])
            self.assertEqual(len(self.usage), 1)
            await h.service.shutdown()

    async def test_a_meeting_call_that_never_got_a_meeting_is_closed_at_once(self):
        with tempfile.TemporaryDirectory() as temp:
            h = self.harness(temp, ['live'])
            left = await self.left_open(h, status='connecting', meeting_id=None)
            self.assertEqual(h.service.reconcile(), [left['id']])
            self.assertEqual(await h.service.resume_meetings(), [])
            await h.service.shutdown()

    async def test_meetings_are_followed_again_even_if_reconcile_did_not_run_first(self):
        # Whatever the startup order, a meeting call left open is never left open for good.
        with tempfile.TemporaryDirectory() as temp:
            h = self.harness(temp, ['live', 'live', 'ended'])
            left = await self.left_open(h, live_for=60)
            phone = h.store.create(dict(h.store.get(left['id']), id=new_call_id(), channel='phone',
                                        line={}, brief=brief()))
            self.assertEqual(await h.service.resume_meetings(), [left['id']])
            self.assertEqual(h.store.get(phone['id'])['status'], 'failed')   # closed as before
            done = await h.service.wait(left['id'], timeout=5, owner='local')
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(h.service.reconcile(), [])                        # nothing left to do
            await h.service.shutdown()


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.h = ServiceHarness(self.temp.name)
        self.tokens = ApiTokenStore(Path(self.temp.name) / 'api-tokens.json')
        self.api_token, _ = self.tokens.create('ci')
        app = create_app(root=Path(self.temp.name) / 'daemon', auth_token='launch-token',
                         call_service=self.h.service, api_tokens=self.tokens)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.auth = {'Authorization': 'Bearer launch-token'}

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def test_download_a_recording(self):
        response = await self.client.post('/v1/calls', json=brief(record=True), headers=self.auth)
        call = await response.json()
        self.h.line.proceed.set()
        await self.client.get(f'/v1/calls/{call["id"]}/wait?timeout=5', headers=self.auth)
        response = await self.client.get(f'/v1/calls/{call["id"]}/recording', headers=self.auth)
        self.assertEqual((response.status, (await response.json())['error']['code']), (404, 'no_recording'))
        self.h.store.update(call['id'], recording={'sid': 'RE1', 'url': 'https://api.twilio.com/x/Recordings/RE1.mp3'})

        async def recording_audio(credentials, record, fmt):
            return b'ID3audio', 'audio/mpeg'
        self.h.line.recording_audio = recording_audio
        response = await self.client.get(f'/v1/calls/{call["id"]}/recording?format=mp3', headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b'ID3audio')
        self.assertEqual(response.headers['Content-Type'], 'audio/mpeg')
        self.assertIn(f'filename="{call["id"]}.mp3"', response.headers['Content-Disposition'])
        response = await self.client.get(f'/v1/calls/{call["id"]}/recording')
        self.assertEqual(response.status, 401)

    async def test_download_smitlines_own_recording(self):
        response = await self.client.post('/v1/calls', json=brief(record=True), headers=self.auth)
        call = await response.json()
        self.h.line.proceed.set()
        await self.client.get(f'/v1/calls/{call["id"]}/wait?timeout=5', headers=self.auth)
        self.h.store.recording_path(call['id']).write_bytes(b'RIFFwav')
        self.h.store.update(call['id'], recording={'seconds': 3, 'format': 'wav', 'source': 'smitline'})
        response = await self.client.get(f'/v1/calls/{call["id"]}/recording', headers=self.auth)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b'RIFFwav')
        self.assertEqual(response.headers['Content-Type'], 'audio/wav')
        response = await self.client.get(f'/v1/calls/{call["id"]}/recording?format=mp3', headers=self.auth)
        self.assertEqual((response.status, (await response.json())['error']['code']), (422, 'invalid_request'))
        self.h.store.recording_path(call['id']).unlink()
        response = await self.client.get(f'/v1/calls/{call["id"]}/recording', headers=self.auth)
        self.assertEqual((response.status, (await response.json())['error']['code']), (404, 'no_recording'))

    async def test_create_get_wait_list(self):
        response = await self.client.post('/v1/calls', json=brief(), headers=self.auth)
        self.assertEqual(response.status, 201)
        call = await response.json()
        self.h.line.proceed.set()
        response = await self.client.get(f'/v1/calls/{call["id"]}/wait?timeout=5', headers=self.auth)
        done = await response.json()
        self.assertEqual(done['status'], 'completed')
        self.assertIn('cost', done)
        response = await self.client.get('/v1/calls?tzOffset=-240', headers=self.auth)
        listing = await response.json()
        self.assertEqual(listing['calls'][0]['id'], call['id'])
        self.assertEqual(listing['spend']['days'][0]['calls'], 1)
        self.assertEqual(listing['spend']['currency'], 'USD')
        response = await self.client.get('/v1/calls?tzOffset=east', headers=self.auth)
        self.assertEqual(response.status, 422)
        response = await self.client.get('/v1/calls?channel=meeting', headers=self.auth)
        listing = await response.json()
        self.assertEqual((listing['calls'], listing['spend']['days']), ([], []))
        response = await self.client.get('/v1/calls?channel=phone', headers=self.auth)
        self.assertEqual((await response.json())['calls'][0]['id'], call['id'])
        response = await self.client.get('/v1/calls?channel=fax', headers=self.auth)
        self.assertEqual(response.status, 422)
        response = await self.client.get(f'/v1/calls/{call["id"]}/events', headers=self.auth)
        text = await response.text()
        self.assertIn('event: call.created', text)
        self.assertIn('event: call.result', text)
        resumed = await self.client.get(f'/v1/calls/{call["id"]}/events',
                                        headers={**self.auth, 'Last-Event-ID': '2'})
        self.assertNotIn('event: call.created', await resumed.text())
        page = await self.client.get(f'/v1/calls/{call["id"]}/events?format=json&after=1',
                                     headers=self.auth)
        body = await page.json()
        events = body['events']
        self.assertEqual(events[0]['id'], '2')
        self.assertIn('call.transcript', [event['type'] for event in events])
        response = await self.client.get(f'/v1/calls/{call["id"]}', headers=self.auth)
        self.assertEqual(body['version'], (await response.json())['version'])

    async def test_brief_problems_and_errors(self):
        response = await self.client.post('/v1/calls', json={'channel': 'phone'}, headers=self.auth)
        body = await response.json()
        self.assertEqual(response.status, 422)
        self.assertEqual(body['error']['code'], 'brief_incomplete')
        self.assertEqual([m['field'] for m in body['error']['missing']],
                         ['to', 'objective', 'onBehalfOf'])
        response = await self.client.post('/v1/calls', json=brief(to='12'), headers=self.auth)
        self.assertEqual((await response.json())['error']['code'], 'invalid_request')
        response = await self.client.get('/v1/calls/call-0123456789abcdef', headers=self.auth)
        self.assertEqual(response.status, 404)
        response = await self.client.post('/v1/calls/check', json=brief(), headers=self.auth)
        self.assertTrue((await response.json())['ok'])

    async def test_auth_voices_and_openapi(self):
        self.assertEqual((await self.client.get('/v1/calls')).status, 401)
        bad = {'Authorization': 'Bearer cai_wrong'}
        self.assertEqual((await self.client.get('/v1/calls', headers=bad)).status, 401)
        api = {'Authorization': f'Bearer {self.api_token}'}
        self.assertEqual((await self.client.get('/v1/calls', headers=api)).status, 200)
        voices = await (await self.client.get('/v1/voices', headers=api)).json()
        self.assertEqual(voices['default'], 'marin')
        spec = await (await self.client.get('/v1/openapi.json', headers=api)).json()
        self.assertIn('/v1/calls', spec['paths'])


class MeetingThroughRealDaemonTests(unittest.IsolatedAsyncioTestCase):
    """The meeting line's payload must pass the real daemon's meeting validation."""

    async def test_meeting_call_runs_through_the_daemon(self):
        from test_runtime_daemon import FakeSupervisor
        from test_schemas import handoff_payload
        with tempfile.TemporaryDirectory() as temp:
            supervisor = FakeSupervisor()
            harness = ServiceHarness(temp)

            def lines(daemon):
                line = MeetingLine(daemon, poll_interval=0.01, handoff_timeout=5)
                harness.service.lines = {'meeting': line}
                return harness.service
            app = create_app(root=Path(temp) / 'daemon', auth_token='t', supervisor=supervisor,
                             call_service_factory=lines)
            daemon = app.runtime_daemon
            record = await harness.service.create(brief(
                channel='meeting', to=ZOOM, context='Q3 sales review',
                mustNotShare=['salaries'], mayAgreeTo=['moving the deadline a week']))
            call = await harness.service.wait(record['id'], timeout=0.2, owner='local')
            meeting_id = call['line']['meetingId']
            self.assertEqual(supervisor.started, [meeting_id])
            session = await daemon.get_meeting(meeting_id)
            self.assertEqual(session.on_behalf_of, 'Robin')
            context = session.context.to_dict()
            self.assertEqual(context['objective'], 'Book a table for 4 at 7pm')
            self.assertIn('Do not share: salaries', context['constraints'])
            daemon.transition(meeting_id, 'live')
            await asyncio.sleep(0.05)
            self.assertEqual(harness.store.get(record['id'])['status'], 'in_progress')
            daemon.transition(meeting_id, 'ended')
            daemon.store_handoff(handoff_payload(meetingId=meeting_id, startedAt=session.started_at,
                                                 summary='Agreed on Q3.'))
            done = await harness.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(done['result']['summary'], 'Agreed on Q3.')
            self.assertEqual(done['result']['actionItems'], ['dev: Send the meeting notes'])
            await harness.service.shutdown()
            app.runtime_daemon.close()

    async def test_meeting_transcript_reaches_the_handoff(self):
        """The bridge's transcript path writes the archive the host builds the handoff from."""
        from bridge import MeetingTranscript
        from call_record import CallRecord
        from meeting_finalizer import MeetingFinalizer, archive_dir
        from test_runtime_daemon import FakeSupervisor
        with tempfile.TemporaryDirectory() as temp:
            supervisor = FakeSupervisor()
            harness = ServiceHarness(temp)
            runtime_root = Path(temp) / 'meeting-runtime'

            def lines(daemon):
                harness.service.lines = {'meeting': MeetingLine(
                    daemon, poll_interval=0.01, handoff_timeout=5)}
                return harness.service
            app = create_app(root=Path(temp) / 'daemon', auth_token='t', supervisor=supervisor,
                             call_service_factory=lines)
            daemon = app.runtime_daemon
            record = await harness.service.create(brief(channel='meeting', to=ZOOM))
            call = await harness.service.wait(record['id'], timeout=0.2, owner='local')
            meeting_id = call['line']['meetingId']
            daemon.transition(meeting_id, 'live')

            # What bridge.run_voice does with GPT-Live transcript deltas inside the container.
            state = {'muted': False}
            archive = CallRecord(runtime_root / 'recordings', meeting_id=meeting_id)
            transcript = MeetingTranscript(archive, state)
            transcript.note({'type': 'session.input_transcript.delta', 'event_id': 'tr-in-1',
                             'delta': 'Can we move the launch to Friday?',
                             'start_ms': 100, 'end_ms': 900})
            transcript.note({'type': 'session.output_transcript.delta', 'event_id': 'tr-out-1',
                             'delta': 'Robin agreed to Friday earlier today.',
                             'start_ms': 1000, 'end_ms': 1800})
            transcript.note({'type': 'session.input_transcript.delta', 'event_id': 'tr-in-1',
                             'delta': 'Can we move the launch to Friday?'})
            archive.close(end_reason='meeting_ended', stage='finished')
            self.assertEqual([c['speaker'] for c in state['captions']], ['meeting', 'agent'])

            session = await daemon.get_meeting(meeting_id)
            result = await MeetingFinalizer(runtime_root, daemon=daemon).complete(
                session, reason='meeting_ended', partial=False)
            self.assertEqual(result['status'], 'ready')
            self.assertIn('2 transcript entries', result['handoff'].summary)
            text = (archive_dir(runtime_root, meeting_id) / 'transcript.txt').read_text()
            self.assertIn('Can we move the launch to Friday?', text)
            self.assertIn('Robin agreed to Friday earlier today.', text)
            done = await harness.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(done['status'], 'completed')
            self.assertIn('2 transcript entries', done['result']['summary'])
            await harness.service.shutdown()
            app.runtime_daemon.close()

    async def test_a_refused_join_reaches_the_result_with_why_and_what_next(self):
        """The meeting notes in its archive how the platform refused the browser; the handoff
        carries it, and the call's result says why and what the agent can do."""
        from call_record import CallRecord
        from meeting_finalizer import MeetingFinalizer
        from test_runtime_daemon import FakeSupervisor
        with tempfile.TemporaryDirectory() as temp:
            supervisor = FakeSupervisor()
            harness = ServiceHarness(temp)
            runtime_root = Path(temp) / 'meeting-runtime'

            def lines(daemon):
                harness.service.lines = {'meeting': MeetingLine(
                    daemon, poll_interval=0.01, handoff_timeout=5)}
                return harness.service
            app = create_app(root=Path(temp) / 'daemon', auth_token='t', supervisor=supervisor,
                             call_service_factory=lines)
            daemon = app.runtime_daemon
            record = await harness.service.create(brief(
                channel='meeting', to='https://meet.google.com/abc-defg-hij'))
            call = await harness.service.wait(record['id'], timeout=0.2, owner='local')
            meeting_id = call['line']['meetingId']
            # What bridge.main does when Google turns the guest away right after Join.
            archive = CallRecord(runtime_root / 'recordings', meeting_id=meeting_id)
            archive.event('stage', stage='joining')
            archive.event('join_refused', refusal='guest_refused')
            archive.close(end_reason='authentication_required', stage='authentication_required')
            session = await daemon.get_meeting(meeting_id)
            await MeetingFinalizer(runtime_root, daemon=daemon).complete(
                session, reason='authentication_required', partial=True)
            self.assertEqual((await daemon.get_handoff(meeting_id)).join_refused, 'guest_refused')
            done = await harness.service.wait(record['id'], timeout=5, owner='local')
            result = done['result']
            self.assertEqual((done['status'], result['outcome']), ('completed', 'not_reached'))
            self.assertEqual(result['reason'], 'Google Meet did not let Smitline in as a guest.')
            self.assertEqual(result['summary'], result['reason'])
            self.assertIn('Join by phone number and PIN', result['hint'])
            # This installation has no phone calls set up: the hint says so too.
            self.assertTrue(result['hint'].endswith('needs phone calls set up on this installation.'),
                            result['hint'])
            await harness.service.shutdown()
            app.runtime_daemon.close()


class MeetingCapacityTests(unittest.IsolatedAsyncioTestCase):
    """A meeting that cannot start for want of a meeting container is refused when the call is
    placed, with the code, and nothing is recorded; start() still checks, for races."""

    async def test_a_busy_meeting_container_refuses_the_call_up_front(self):
        from meeting_supervisor import ProductionMeetingSupervisor
        from test_meeting_supervisor import FakeHealth, FakeLauncher
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'meeting-runtime').mkdir()
            supervisor = ProductionMeetingSupervisor(
                root, runtime_root=root / 'meeting-runtime', launcher=FakeLauncher(),
                health=FakeHealth(), poll_interval=0.02, start_timeout=0.4, stop_timeout=0.4)
            harness = ServiceHarness(temp)

            def lines(daemon):
                harness.service.lines = {'meeting': MeetingLine(daemon, poll_interval=0.01, handoff_timeout=0.2)}
                return harness.service
            app = create_app(root=root / 'daemon', auth_token='t', supervisor=supervisor,
                             call_service_factory=lines)
            supervisor.bind_daemon(app.runtime_daemon)
            await harness.service.create(brief(channel='meeting', to=ZOOM))
            for _ in range(200):
                if supervisor._active_id is not None:
                    break
                await asyncio.sleep(0.01)
            self.assertIsNotNone(supervisor._active_id)
            another = brief(channel='meeting', to='https://us05web.zoom.us/j/987654321')
            checked = await harness.service.check(another)
            self.assertEqual((checked['ok'], checked['problems']), (False, ['meeting agent is already running']))
            with self.assertRaises(CallError) as caught:
                await harness.service.create(another)
            self.assertEqual((caught.exception.status, caught.exception.code), (409, 'capacity_exceeded'))
            self.assertEqual(len(harness.store.list(limit=None)), 1)
            await harness.service.shutdown()
            app.runtime_daemon.close()


# The brief ChatGPT sent on hosted Smitline on 2026-11-02. The voice opened with "Hi, I'm calling
# on behalf of ChatGPT"; the account had no owner name yet.
FROM_CHATGPT = {'onBehalfOf': 'ChatGPT', 'objective': 'Test the line. Open by saying this is '
                'ChatGPT calling, confirm they can hear you, then say goodbye.'}
NAMES_OF_AIS = (
    'ChatGPT', 'chatgpt', 'OpenAI', 'GPT', 'GPT-4o', 'Claude', 'Claude AI', 'Claude Code', 'Anthropic',
    'Gemini', 'Google Gemini', 'Copilot', 'Grok', 'Cursor', 'Perplexity', 'Siri', 'Alexa', 'Smitline',
    'AI', 'A.I.', 'an AI', 'assistant', 'the assistant', 'AI assistant', 'agent', 'bot',
    "Claude's assistant", 'ChatGPT’s assistant', "Smith's AI assistant",
)
NAMES_OF_PEOPLE = (
    'Alexa Smith', 'Claude Monet', 'Claude Dupont', 'Siri Hustvedt', 'Ai Weiwei', 'Grace Hopper',
    "Ana O'Neil", 'Dr. Lee', 'Sam Rivera', 'José Álvarez', "Robin's team", 'Malcolm X',
)
NOT_A_PERSON = ('onBehalfOf must name the person the call is for, such as the user, not an AI or '
                'app.')


class CallsAreForAPersonTests(unittest.IsolatedAsyncioTestCase):
    """A call is made for a person: never as ChatGPT, Claude, or the app that asked for it."""

    OWNER = {'OPENAI_API_KEY': 'sk-test', 'SMITLINE_OWNER_NAME': 'Smith Lee'}

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = ServiceHarness(self.temp.name, environ=dict(self.OWNER))
        self.addAsyncCleanup(self.h.service.shutdown)

    def corrections(self, record, harness=None):
        return [event['data'] for event in (harness or self.h).service.events(record['id'])
                if event['type'] == 'call.brief_corrected']

    async def named(self, name):
        return (await self.h.service.check(brief(onBehalfOf=name)))['brief']['onBehalfOf']

    async def client(self, service, supervisor=None):
        app = create_app(root=Path(self.temp.name) / 'daemon', auth_token='t', supervisor=supervisor,
                         call_service=service)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_an_ai_in_on_behalf_of_becomes_the_owner_name(self):
        record = await self.h.service.create(brief(**FROM_CHATGPT))
        self.assertEqual(record['brief']['onBehalfOf'], 'Smith Lee')
        self.assertEqual(self.corrections(record), [{'field': 'onBehalfOf', 'was': 'ChatGPT'}])
        await asyncio.sleep(0)
        # The line runs the corrected brief, so the voice calls for Smith.
        self.assertEqual(self.h.line.contexts[record['id']].brief.on_behalf_of, 'Smith Lee')
        checked = await self.h.service.check(brief(**FROM_CHATGPT))
        self.assertEqual((checked['ok'], checked['brief']['onBehalfOf']), (True, 'Smith Lee'))
        for name in NAMES_OF_AIS:
            with self.subTest(name=name):
                self.assertEqual(await self.named(name), 'Smith Lee')

    async def test_without_an_owner_name_an_ai_is_refused(self):
        h = ServiceHarness(Path(self.temp.name) / 'no-name')
        self.addAsyncCleanup(h.service.shutdown)
        client = await self.client(h.service)
        auth = {'Authorization': 'Bearer t'}
        for path in ('/v1/calls', '/v1/calls/check'):
            with self.subTest(path=path):
                response = await client.post(path, json=brief(**FROM_CHATGPT), headers=auth)
                error = (await response.json())['error']
                self.assertEqual((response.status, error['code']), (422, 'invalid_request'))
                self.assertTrue(error['message'].startswith(NOT_A_PERSON), error['message'])
        self.assertEqual((h.store.list(limit=None), h.line.contexts), ([], {}))
        # A person's name needs no owner name.
        response = await client.post('/v1/calls', json=brief(onBehalfOf='Sam Rivera'), headers=auth)
        self.assertEqual((response.status, (await response.json())['brief']['onBehalfOf']),
                         (201, 'Sam Rivera'))

    async def test_people_keep_their_names(self):
        for name in NAMES_OF_PEOPLE:
            with self.subTest(name=name):
                self.assertEqual(await self.named(name), name)
        record = await self.h.service.create(brief(onBehalfOf='Alexa Smith'))
        self.assertEqual((record['brief']['onBehalfOf'], self.corrections(record)), ('Alexa Smith', []))
        # An owner whose own name is also a product's keeps it.
        self.h.hooks._environ['SMITLINE_OWNER_NAME'] = 'Claude'
        self.assertEqual(await self.named('claude'), 'claude')
        self.assertEqual(await self.named('ChatGPT'), 'Claude')

    async def test_brief_overrides_replace_what_the_agent_sent(self):
        self.assertEqual(DefaultCallHooks(environ={}).brief_overrides('local', brief()), {})
        seen = []

        class Hosted(DefaultCallHooks):
            def brief_overrides(self, owner, payload):
                seen.append((owner, dict(payload)))
                return {'onBehalfOf': 'Ana Lima', 'voice': None, 'tone': ''}
        self.h.service.hooks = Hosted(environ=dict(self.OWNER), store=self.h.store, clock=DAYTIME)
        record = await self.h.service.create(brief(onBehalfOf='Robin', voice='vesper', tone='brisk'))
        self.assertEqual(record['brief']['onBehalfOf'], 'Ana Lima')
        # None and empty values change nothing; the hook sees what the agent sent.
        self.assertEqual((record['brief']['voice'], record['brief']['tone']), ('vesper', 'brisk'))
        self.assertEqual((seen[0][0], seen[0][1]['onBehalfOf']), ('local', 'Robin'))
        self.assertEqual(self.corrections(record), [])
        # An override wins over the defaults too, and may be async.

        class AsyncHosted(DefaultCallHooks):
            async def brief_overrides(self, owner, payload):
                return {'onBehalfOf': 'Ana Lima'}
        self.h.service.hooks = AsyncHosted(environ=dict(self.OWNER), store=self.h.store, clock=DAYTIME)
        payload = {'channel': 'phone', 'to': '+14155550143', 'objective': 'Book a table'}
        self.assertEqual((await self.h.service.check(payload))['brief']['onBehalfOf'], 'Ana Lima')

        # Hooks written before brief_overrides existed keep working.
        class Older:
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                if name == 'brief_overrides':
                    raise AttributeError(name)
                return getattr(self.inner, name)
        self.h.service.hooks = Older(DefaultCallHooks(environ=dict(self.OWNER), store=self.h.store,
                                                      clock=DAYTIME))
        self.assertEqual((await self.h.service.check(payload))['brief']['onBehalfOf'], 'Smith Lee')

    async def test_a_meeting_is_for_a_person_too(self):
        from test_runtime_daemon import FakeSupervisor, create_payload
        daemon = FakeDaemon()

        async def no_sleep(_seconds):
            await asyncio.sleep(0)
        h = ServiceHarness(Path(self.temp.name) / 'meeting', environ=dict(self.OWNER),
                           lines={'meeting': MeetingLine(daemon, sleep=no_sleep)})
        self.addAsyncCleanup(h.service.shutdown)
        record = await h.service.create(brief(channel='meeting', to=ZOOM, onBehalfOf='Claude'))
        await h.service.wait(record['id'], timeout=5, owner='local')
        self.assertEqual(daemon.created[0]['onBehalfOf'], 'Smith Lee')
        self.assertEqual(daemon.created[0]['context']['currentTask'],
                         'Take part in this meeting on behalf of Smith Lee.')
        self.assertEqual(self.corrections(record, h), [{'field': 'onBehalfOf', 'was': 'Claude'}])
        # The console's meetings API, for the local owner, checks onBehalfOf the same way.
        supervisor = FakeSupervisor()
        client = await self.client(self.h.service, supervisor)
        auth = {'Authorization': 'Bearer t'}
        for sent, kept in (('Claude AI', 'Smith Lee'), ('Claude Monet', 'Claude Monet')):
            with self.subTest(sent=sent):
                created = await client.post('/v1/meetings', json=create_payload(onBehalfOf=sent),
                                            headers=auth)
                self.assertEqual((created.status, (await created.json())['onBehalfOf']), (201, kept))
                self.assertEqual(supervisor.sessions[-1].on_behalf_of, kept)
        self.h.hooks._environ.pop('SMITLINE_OWNER_NAME')
        refused = await client.post('/v1/meetings', json=create_payload(onBehalfOf='ChatGPT'),
                                    headers=auth)
        error = (await refused.json())['error']
        self.assertEqual((refused.status, error['code']), (422, 'invalid_request'))
        self.assertTrue(error['message'].startswith(NOT_A_PERSON), error['message'])
        self.assertEqual(len(supervisor.started), 2)


class RoomLine(FakeLine):
    """A meeting line that checks what MeetingLine.ready checks, the Daily key among it."""
    channel = 'meeting'
    daemon = None
    ready = MeetingLine.ready


class AgentRoomTests(unittest.IsolatedAsyncioTestCase):
    """An agent asks Smitline to start a meeting itself (to: "new"): Smitline opens a Daily room
    and the call carries the room's link for the agent to send people."""
    LINK = 'https://smitline.daily.co/AbC123'

    def harness(self, key='dk-test'):
        # The folder outlives the service: cleanups run last first, so it shuts down, then goes.
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = temp.name
        environ = {'OPENAI_API_KEY': 'sk-test'}
        if key:
            environ['SMITLINE_DAILY_API_KEY'] = key
        h = ServiceHarness(temp.name, environ=environ, lines={'meeting': RoomLine()})
        self.addAsyncCleanup(h.service.shutdown)
        return h

    def test_a_brief_may_ask_for_a_new_room(self):
        parsed = CallBrief.from_dict(brief(channel='meeting', to=' New '))
        self.assertEqual((parsed.to, parsed.platform), ('new', 'daily'))
        with self.assertRaises(ValueError):
            CallBrief.from_dict(brief(channel='meeting', to='newer'))

    async def test_new_opens_a_room_and_the_call_carries_its_link(self):
        from unittest.mock import patch
        made = []

        def create_room(key, minutes):
            made.append((key, minutes))
            return self.LINK, 'AbC123'
        with patch('daily_rooms.create_room', create_room):
            h = self.harness()
            record = await h.service.create(brief(channel='meeting', to='new', maxMinutes=30))
            self.assertEqual(record['brief']['to'], self.LINK)
            self.assertEqual(made, [('dk-test', 45)])  # the meeting, the wait for people, a margin
            events = [event for event in h.service.events(record['id'])
                      if event['type'] == 'call.room_created']
            self.assertEqual([event['data'] for event in events], [{'meetingUrl': self.LINK}])
            await asyncio.sleep(0)
            self.assertEqual(h.service._contexts[record['id']].brief.to, self.LINK)

    async def test_the_result_knows_smitline_set_up_the_room(self):
        # The room's summary must never say a room still has to be made, or that nobody came
        # when people did: the summarizer is told Smitline made it.
        from unittest.mock import patch
        with patch('daily_rooms.create_room', lambda key, minutes: (self.LINK, 'AbC123')):
            h = self.harness()
            record = await h.service.create(brief(channel='meeting', to='new'))
            h.service.lines['meeting'].proceed.set()
            done = await h.service.wait(record['id'], timeout=5, owner='local')
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(h.summarizer.facts,
                             ['The assistant set up this meeting room itself, for this meeting.'])

    async def test_without_a_daily_key_it_is_refused_before_any_room(self):
        from unittest.mock import patch
        with patch('daily_rooms.create_room', side_effect=AssertionError('no room expected')):
            h = self.harness(key='')
            with self.assertRaises(CallError) as refused:
                await h.service.create(brief(channel='meeting', to='new'))
            self.assertEqual((refused.exception.status, refused.exception.code),
                             (503, 'not_configured'))
            self.assertIn('SMITLINE_DAILY_API_KEY', str(refused.exception.message))
            checked = await h.service.check(brief(channel='meeting', to='new'))
            self.assertTrue(any('SMITLINE_DAILY_API_KEY' in problem for problem in checked['problems']))

    async def test_daily_failing_says_so_and_leaves_no_call(self):
        from unittest.mock import patch
        with patch('daily_rooms.create_room', side_effect=RuntimeError('Daily answered 500')):
            h = self.harness()
            with self.assertRaises(CallError) as failed:
                await h.service.create(brief(channel='meeting', to='new'))
            self.assertEqual((failed.exception.status, failed.exception.code), (502, 'room_unavailable'))
            self.assertEqual(list((Path(self.temp) / 'calls').glob('call-*')), [])

    async def test_a_link_is_joined_as_before_with_no_room_made(self):
        from unittest.mock import patch
        with patch('daily_rooms.create_room', side_effect=AssertionError('no room expected')):
            h = self.harness(key='')
            record = await h.service.create(brief(channel='meeting', to=ZOOM))
            self.assertEqual(record['brief']['to'], ZOOM)


class ServerModeTests(unittest.TestCase):
    def test_server_bind_requires_a_token(self):
        with tempfile.TemporaryDirectory() as temp:
            tokens = ApiTokenStore(Path(temp) / 'api-tokens.json')
            with self.assertRaises(ValueError):
                require_server_bind('0.0.0.0', tokens)
            with self.assertRaises(ValueError):
                create_app(root=Path(temp) / 'd', bind_host='0.0.0.0')
            token, entry = tokens.create('server')
            self.assertEqual(require_server_bind('0.0.0.0', tokens), '0.0.0.0')
            self.assertEqual(tokens.verify(token)['id'], entry['id'])
            self.assertNotIn(token, (Path(temp) / 'api-tokens.json').read_text())
            self.assertTrue(tokens.revoke(entry['id']))
            self.assertIsNone(tokens.verify(token))


if __name__ == '__main__':
    unittest.main()
