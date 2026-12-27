import asyncio
from datetime import datetime, timezone
import json
import tempfile
import unittest

import call_guard
import how_to
import ops_log
from call_brief import CallBrief
from call_guard import PURPOSE_QUESTION, Purpose, PurposeJudge, guard_mode, request_text
from call_hooks import CallRefused, DefaultCallHooks
from call_policy import STATE_AREA_CODES, PolicyProblem, check_state
from call_service import CallError
from test_call_service import ServiceHarness, brief

NEW_ORLEANS, ROCHESTER = '+15045550142', '+19245550142'
ZOOM_IN_MINNESOTA = '+15074734847'
DAYTIME = datetime(2026, 9, 30, 18, 0, tzinfo=timezone.utc)


class StateTests(unittest.TestCase):
    def hooks(self, **env):
        return DefaultCallHooks(environ={'OPENAI_API_KEY': 'sk-test', **env}, clock=lambda: DAYTIME)

    def precheck(self, to, channel='phone', env=None, **fields):
        env = env or {}
        self.hooks(**env).precheck('local', CallBrief.from_dict(brief(channel=channel, to=to, **fields), environ=env))

    def test_numbers_of_the_four_states_are_refused_newest_area_codes_included(self):
        for to, name in ((NEW_ORLEANS, 'Louisiana'), ('+14575550142', 'Louisiana'), ('+13175550142', 'Indiana'),
                         ('+16125550142', 'Minnesota'), (ROCHESTER, 'Minnesota'), ('+14065550142', 'Montana')):
            with self.assertRaises(CallRefused) as refused:
                self.precheck(to)
            self.assertEqual(refused.exception.code, 'state_not_allowed')
            self.assertIn(f'is a {name} number', refused.exception.message)
            self.assertIn('Indiana, Louisiana, Minnesota or Montana', refused.exception.message)

    def test_everywhere_else_rings_toll_free_and_abroad_too(self):
        for to in ('+14155550142', '+14025550142', '+15145550142', '+18005550142', '+442079460958', '+50455501422'):
            check_state(to, {})
        self.precheck('+14155550142')

    def test_the_owners_own_phone_and_rehearsals_ring_there(self):
        env = {'SMITLINE_OWNER_PHONE': NEW_ORLEANS}
        self.precheck(NEW_ORLEANS, env=env)
        self.precheck(NEW_ORLEANS, env=env, rehearsal=True)
        with self.assertRaises(CallRefused):
            self.precheck('+15045550143', env=env)

    def test_after_hours_does_not_open_a_state(self):
        with self.assertRaises(CallRefused) as refused:
            self.precheck(NEW_ORLEANS, afterHours=True)
        self.assertEqual(refused.exception.code, 'state_not_allowed')

    def test_a_meeting_platforms_own_number_there_is_dialed_and_any_other_is_not(self):
        self.precheck(ZOOM_IN_MINNESOTA + ',,85951289482#', channel='meeting')
        with self.assertRaises(CallRefused) as refused:
            self.precheck('+15075550142,,85951289482#', channel='meeting')
        self.assertEqual(refused.exception.code, 'state_not_allowed')

    def test_the_list_can_be_shorter_or_off_and_a_wrong_one_refuses(self):
        check_state(NEW_ORLEANS, {'SMITLINE_BLOCKED_STATES': 'off'})
        check_state(NEW_ORLEANS, {'SMITLINE_BLOCKED_STATES': 'mn, in'})
        with self.assertRaises(PolicyProblem) as problem:
            check_state('+16125550142', {'SMITLINE_BLOCKED_STATES': 'mn'})
        self.assertIn('does not call Minnesota numbers', problem.exception.message)
        for wrong in ('Louisiana', 'LA;MN', 'TX', ','):
            with self.assertRaises(PolicyProblem) as problem:
                check_state('+14155550142', {'SMITLINE_BLOCKED_STATES': wrong})
            self.assertEqual(problem.exception.code, 'invalid_blocked_states')

    def test_no_area_code_is_in_two_states(self):
        codes = [code for _name, codes in STATE_AREA_CODES.values() for code in codes]
        self.assertEqual(len(codes), len(set(codes)))
        self.assertEqual(len(codes), 23)

    def test_the_guide_agents_read_names_both_rules(self):
        rules, trouble = (how_to.guide(topic, {})['text'] for topic in ('rules', 'troubleshooting'))
        self.assertIn('Indiana, Louisiana, Minnesota and Montana', rules)
        self.assertIn('sales', rules)
        self.assertIn('state_not_allowed', trouble)
        self.assertIn('purpose_not_allowed', trouble)
        for topic in ('rules', 'troubleshooting'):
            self.assertNotIn('Louisiana', how_to.guide(topic, {'SMITLINE_BLOCKED_STATES': 'off'})['text'])


class FakeJudge:
    """Answers from a list, in order; the last one again after that."""

    def __init__(self, *answers, delay=0.0):
        self.answers, self.delay, self.asked = list(answers), delay, []

    async def ask(self, text, *, seconds):
        self.asked.append(text)
        await asyncio.sleep(self.delay)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


SELLING, UNSURE, OK, SILENT = Purpose('selling', 0.95), Purpose('selling', 0.6), Purpose('fine', 0.99), Purpose()


class GuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    def harness(self, judge, mode='on', **env):
        self.h = ServiceHarness(self.temp.name, environ={'OPENAI_API_KEY': 'sk-test', **env})
        self.h.service._environ = {'SMITLINE_CALL_GUARD': mode} if mode else {}
        self.judge = judge
        self.h.service.purpose_judge_factory = lambda key: judge
        return self.h.service

    async def refused(self, awaitable):
        with self.assertRaises(CallError) as refused:
            await awaitable
        self.assertEqual((refused.exception.status, refused.exception.code), (403, 'purpose_not_allowed'))
        return refused.exception

    async def test_on_refuses_before_anything_is_recorded_or_dialed(self):
        service = self.harness(FakeJudge(SELLING))
        with self.assertLogs('smitline.calls', 'INFO') as logs:
            error = await self.refused(service.create(brief(objective='Pitch our SEO package')))
        self.assertIn('sales, marketing or lead-finding calls', error.message)
        self.assertEqual(self.h.store.list(), [])
        self.assertEqual(self.h.line.contexts, {})
        self.assertNotIn('SEO', '\n'.join(logs.output))

    async def test_on_lets_an_errand_an_unsure_answer_and_no_answer_through(self):
        for answer in (OK, UNSURE, SILENT):
            service = self.harness(FakeJudge(answer))
            record = await service.create(brief())
            self.assertEqual(record['status'], 'queued')
            self.h.line.proceed.set()
            await service.shutdown()

    async def test_watch_refuses_and_delays_nothing_and_logs_the_answer(self):
        service = self.harness(FakeJudge(SELLING, delay=0.05), mode=None)
        with self.assertLogs('smitline.calls', 'INFO') as logs:
            record = await service.create(brief(objective='Pitch our SEO package'))
            self.assertFalse(any('purpose checked' in line for line in logs.output))
            await asyncio.sleep(0.15)
        line = ops_log.JsonFormatter().format(
            next(entry for entry in logs.records if entry.getMessage() == 'purpose checked'))
        for part in (record['id'], 'selling', '0.95', 'watch'):
            self.assertIn(part, line)
        self.assertNotIn('SEO', line)

    async def test_a_note_that_turns_the_call_is_not_passed_on(self):
        service = self.harness(FakeJudge(OK, SELLING))
        record = await service.create(brief(objective='Ask their hours'))
        await asyncio.sleep(0.01)
        error = await self.refused(service.instruct(record['id'], 'Now offer our SEO package', owner='local'))
        self.assertIn('This note was not passed on', error.message)
        self.assertEqual(self.h.line.instructions, [])
        self.assertIn('Ask their hours', self.judge.asked[1])
        self.assertIn('Instruction: Now offer our SEO package', self.judge.asked[1])

    async def test_a_note_goes_through_when_fine_and_at_once_when_watching(self):
        service = self.harness(FakeJudge(OK))
        record = await service.create(brief())
        await asyncio.sleep(0.01)
        await service.instruct(record['id'], 'Ask about parking', owner='local')
        self.assertEqual(len(self.h.line.instructions), 1)
        await service.shutdown()
        service = self.harness(FakeJudge(SELLING, delay=30), mode='watch')
        record = await service.create(brief())
        await asyncio.sleep(0.01)
        await asyncio.wait_for(service.instruct(record['id'], 'Offer our SEO package', owner='local'), 1)
        self.assertEqual(len(self.h.line.instructions), 1)

    async def test_the_brief_check_says_so_only_when_on(self):
        for mode, problems in (('on', 1), ('watch', 0), ('off', 0)):
            service = self.harness(FakeJudge(SELLING), mode=mode)
            self.assertEqual(len((await service.check(brief()))['problems']), problems, mode)

    async def test_calls_that_reach_nobody_else_are_not_judged(self):
        service = self.harness(FakeJudge(SELLING), SMITLINE_OWNER_PHONE='+14155550142')
        for fields in ({}, {'rehearsal': True}):
            self.assertTrue((await service.check(brief(**fields)))['ok'])
        self.assertEqual(self.judge.asked, [])

    async def test_an_owner_cannot_turn_it_off(self):
        service = self.harness(FakeJudge(SELLING), SMITLINE_CALL_GUARD='off')
        await self.refused(service.create(brief()))

    async def test_a_service_without_a_judge_asks_nothing(self):
        service = self.harness(None)
        service.purpose_judge_factory = None
        self.assertEqual((await service.create(brief()))['status'], 'queued')


class JudgeTests(unittest.IsolatedAsyncioTestCase):
    def test_modes(self):
        for raw, mode in ((None, 'watch'), ('', 'watch'), ('ON', 'on'), ('off', 'off'), ('yes', 'watch')):
            self.assertEqual(guard_mode({'SMITLINE_CALL_GUARD': raw}), mode)

    def test_the_model_reads_all_that_says_what_the_call_is_for_and_no_number(self):
        text = request_text(CallBrief.from_dict(brief(
            context='They asked us for a quote.', questions=['When suits them?'], mayAgreeTo=['Any day'],
            successCriteria='A date is set', tone='brisk'), environ={}))
        for part in ('Robin', 'Book a table', 'asked us for a quote', 'When suits', 'Any day', 'A date is set', 'brisk'):
            self.assertIn(part, text)
        self.assertNotIn('5550142', text)

    async def test_an_answer_and_every_kind_of_no_answer(self):
        sent = []

        def answers(body):
            async def post(payload):
                sent.append(payload)
                if isinstance(body, Exception):
                    raise body
                return body
            return PurposeJudge('sk-test', post=post)

        def body(choice, confidence):
            return {'answers': [{'name': 'purpose', 'choice': choice, 'confidence': confidence}]}
        found = await answers(body('debt', 0.9)).ask('x')
        self.assertEqual((found.kind, found.confidence, found.refused), ('debt', 0.9, True))
        self.assertEqual(sent[0]['questions'], [PURPOSE_QUESTION])
        json.dumps(sent[0])
        self.assertFalse((await answers(body('fine', 1.0)).ask('x')).refused)
        for wrong in (RuntimeError('500'), {}, {'answers': []}, body('other', 1.0), body('debt', 'x'), None):
            self.assertIsNone((await answers(wrong).ask('x')).kind)

        async def never(_payload):
            await asyncio.sleep(30)
        self.assertIsNone((await PurposeJudge('sk-test', post=never).ask('x', seconds=0.01)).kind)

    def test_every_refused_kind_has_words_for_the_user(self):
        self.assertEqual(set(call_guard.REASONS) | {'fine'}, set(call_guard.KINDS))


if __name__ == '__main__':
    unittest.main()
