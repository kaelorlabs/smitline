"""A start_call sent again never dials the same person, or joins the same meeting, twice."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

import ops_log
from api_tokens import ApiTokenStore
from call_brief import CallBrief
from call_hooks import CallRefused
from call_repeats import NEW_ROOM_REPEAT_SECONDS, destinations_of, same_request
from call_service import CallError
from call_store import TERMINAL, new_call_id
from runtime_daemon import create_app
from test_call_service import ZOOM, FakeLine, RoomLine, ServiceHarness, brief

TEAMS_CHAT = 'https://teams.microsoft.com/l/meetup-join/19%3ameeting_YWJj%40thread.v2/0'
TEAMS_CHANNEL = 'https://teams.microsoft.com/l/meetup-join/19%3aabc%40thread.tacv2/'
PRECHECK = 'precheck'
STARTED = 'call_started'


def meeting(to=ZOOM, **overrides):
    return brief(channel='meeting', to=to, **overrides)


def goes_to(payload):
    return destinations_of(CallBrief.from_dict(payload))


async def settle(predicate, message='it did not happen in time'):
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(message)


class DestinationTests(unittest.TestCase):
    """The number or the meeting itself, not the way a brief happens to write it."""

    def same(self, *payloads):
        names = [goes_to(payload) for payload in payloads]
        for other in names[1:]:
            self.assertTrue(names[0] & other, names)

    def different(self, *payloads):
        names = [goes_to(payload) for payload in payloads]
        for index, name in enumerate(names):
            for other in names[index + 1:]:
                self.assertFalse(name & other, names)

    def test_a_phone_number_however_it_is_written(self):
        self.same(brief(to='+14155550142'), brief(to='+1 (415) 555-0142'), brief(to='+1.415.555.0142'))
        self.different(brief(to='+14155550142'), brief(to='+14155550143'))

    def test_a_zoom_meeting_by_its_number(self):
        self.same(meeting('https://us05web.zoom.us/j/85951289482?pwd=abc'),
                  meeting('https://us05web.zoom.us/j/85951289482?pwd=def.1&uname=x#success'),
                  meeting('https://zoom.us/j/85951289482/'),
                  meeting('https://acme.zoom.us/wc/join/85951289482'),
                  meeting('https://zoom.us/wc/85951289482?pwd=abc'),
                  meeting('https://zoom.us/wc/85951289482/join?pwd=abc'),
                  meeting('https://zoom.us/wc/85951289482/start'))
        self.different(meeting('https://zoom.us/j/85951289482?pwd=abc'),
                       meeting('https://zoom.us/j/85951289483?pwd=abc'))
        # The web client's addresses end in the same word: it is never the meeting's name.
        self.different(meeting('https://zoom.us/wc/85951289482/join?pwd=abc'),
                       meeting('https://zoom.us/wc/85951289483/join?pwd=abc'))

    def test_a_teams_meeting_by_its_chat_and_in_a_channel_by_its_post(self):
        self.same(meeting(TEAMS_CHAT + '?context=%7b%22Tid%22%3a%22a%22%7d'),
                  meeting('https://teams.microsoft.com/l/meetup-join/19%3Ameeting_YWJj%40thread.v2/0'),
                  meeting('https://teams.microsoft.com/l/meetup-join/19:meeting_YWJj@thread.v2/0?anon=true'))
        self.same(meeting('https://teams.live.com/meet/9312345678901?p=abc'),
                  meeting('https://teams.live.com/meet/9312345678901?p=xyz'))
        self.different(meeting(TEAMS_CHAT), meeting(TEAMS_CHANNEL + '1700000000000'),
                       meeting(TEAMS_CHANNEL + '1700000000001'),
                       meeting('https://teams.live.com/meet/9312345678901'))

    def test_a_google_meet_and_a_daily_room(self):
        self.same(meeting('https://meet.google.com/abc-defg-hij'),
                  meeting('https://meet.google.com/ABC-defg-hij/?authuser=1&pli=1'))
        self.different(meeting('https://meet.google.com/abc-defg-hij'),
                       meeting('https://meet.google.com/abc-defg-hik'))
        self.same(meeting('https://smitline.daily.co/AbC123'),
                  meeting('https://smitline.daily.co/AbC123/?t=x'))
        self.different(meeting('https://smitline.daily.co/AbC123'),
                       meeting('https://smitline.daily.co/abc123'),
                       meeting('https://other.daily.co/AbC123'))

    def test_a_meeting_by_its_link_and_by_phone_is_one_meeting(self):
        self.same(meeting('https://zoom.us/j/85951289482?pwd=abc'),
                  meeting('+14388097799,,85951289482#,,,,*123456#'),
                  meeting('+16465588656', dialIn={'meetingId': '859 5128 9482', 'platform': 'zoom'}))
        teams = {'number': '+14388097799', 'meetingId': '123456789', 'platform': 'teams'}
        both = meeting(TEAMS_CHAT, dialIn=teams)
        self.same(both, meeting(TEAMS_CHAT))
        self.same(both, meeting(None, dialIn=dict(teams, number='+13238494874')))
        # Teams' phone ID is not the one in a link, and a short code goes with its own number.
        self.different(meeting('https://teams.live.com/meet/123456789'), meeting(None, dialIn=teams))
        self.different(meeting('+14155550142', dialIn={'meetingId': '1234'}),
                       meeting('+14155550143', dialIn={'meetingId': '1234'}))

    def test_a_phone_call_and_a_meeting_on_one_number_are_two_things(self):
        self.different(brief(to='+14388097799'), meeting('+14388097799,,85951289482#'))

    def test_a_new_room_is_the_same_only_for_the_same_request(self):
        self.same(meeting('new'), meeting(' New ', objective=' Book a table  for 4 at 7pm'))
        self.different(meeting('new'), meeting('new', objective='Plan the launch'))


class SameRequestTests(unittest.TestCase):
    def same(self, first, second, minutes_given=None):
        stored = json.loads(json.dumps(CallBrief.from_dict(first).to_dict()))  # as kept on disk
        given = 'maxMinutes' in second if minutes_given is None else minutes_given
        return same_request(stored, CallBrief.from_dict(second), minutes_given=given)

    def test_spacing_unicode_form_and_what_was_left_empty_do_not_matter(self):
        first = brief(context='The  patio is fine.\n', questions=['How long?'], tone='Caf\u00e9 calm',
                      contact={'name': 'Ana'})
        again = brief(context='The patio is fine.', questions=['How  long? '], tone='Cafe\u0301 calm',
                      contact={'name': 'Ana'}, objective=' Book a table for 4 at 7pm\n', mayAgreeTo=[],
                      successCriteria=None, rehearsal=False, phoneMenus=True)
        self.assertTrue(self.same(first, again))
        self.assertTrue(self.same(brief(context='Q3 review'),
                                  brief(context={'summary': 'Q3 review', 'facts': []})))

    def test_anything_the_call_would_do_differently_matters(self):
        for change in ({'objective': 'Book a table for 5 at 7pm'}, {'context': 'The patio is fine.'},
                       {'questions': ['How long?']}, {'mayAgreeTo': ['8pm']}, {'mustNotShare': ['the price']},
                       {'voice': 'cinder'}, {'language': 'fr'}, {'record': True}, {'rehearsal': True},
                       {'canDo': 'look things up'}, {'notify': {'webhookUrl': 'https://example.com/h'}},
                       {'onBehalfOf': 'Sam'}, {'maxMinutes': 3}):
            with self.subTest(change=change):
                self.assertFalse(self.same(brief(), brief(**change)))
        # Case can be the correction: a code read wrong the first time.
        self.assertFalse(self.same(brief(context='The code is Ab12.'), brief(context='The code is AB12.')))

    def test_a_length_the_request_leaves_out_says_nothing(self):
        # A hosted service cuts the default to what the wallet affords, which the first call changed.
        self.assertTrue(self.same(brief(maxMinutes=10), brief(maxMinutes=4), minutes_given=False))
        self.assertFalse(self.same(brief(maxMinutes=10), brief(maxMinutes=4)))
        self.assertTrue(self.same(brief(maxMinutes=15), brief()))


class CallsOnce(unittest.IsolatedAsyncioTestCase):
    """A service with a phone line, a meeting line and rooms, noting what its hooks are asked."""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.phone, self.meetings = FakeLine(), RoomLine()
        self.h = ServiceHarness(self.temp.name, lines={'phone': self.phone, 'meeting': self.meetings},
                                environ={'OPENAI_API_KEY': 'sk-test', 'SMITLINE_DAILY_API_KEY': 'dk-test'})
        self.service = self.h.service
        self.addAsyncCleanup(self.service.shutdown)
        self.asked = []
        precheck = self.h.hooks.precheck

        def counted(owner, call):
            self.asked.append(PRECHECK)
            return precheck(owner, call)
        self.h.hooks.precheck = counted
        self.h.hooks.call_started = lambda owner, record: self.asked.append(STARTED)
        self.rooms = []

        def create_room(key, minutes):
            self.rooms.append(f'https://smitline.daily.co/Room{len(self.rooms)}')
            return self.rooms[-1], f'Room{len(self.rooms)}'
        patcher = patch('daily_rooms.create_room', create_room)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def live(self, payload, status='in_progress'):
        """A call under way: started, on its line, and at `status`."""
        record = await self.service.create(payload)
        line = self.phone if payload['channel'] == 'phone' else self.meetings
        await settle(lambda: record['id'] in line.contexts)
        self.assertEqual(self.h.store.get(record['id'])['status'], status)
        return record

    async def finish(self, record):
        line = self.phone if record['channel'] == 'phone' else self.meetings
        line.proceed.set()
        done = await self.service.wait(record['id'], timeout=5, owner='local')
        self.assertIn(done['status'], TERMINAL)
        line.proceed = asyncio.Event()
        return done

    def calls(self):
        return [record['id'] for record in self.h.store.list(limit=None)]

    async def refused(self, payload):
        with self.assertRaises(CallError) as caught:
            await self.service.create(payload)
        return caught.exception


class TheSameCallTwiceTests(CallsOnce):
    async def test_the_same_request_again_answers_with_its_call_and_dials_nobody(self):
        first = await self.live(brief(notify={'webhookUrl': 'https://example.com/h'}))
        again = await self.service.create(brief(to='+1 (415) 555-0142', objective='Book a table for 4 at 7pm ',
                                                notify={'webhookUrl': 'https://example.com/h'}))
        self.assertEqual(again['id'], first['id'])
        self.assertIs(again['alreadyStarted'], True)
        self.assertEqual(again['notice'], 'This call was already started by the same request, so the '
                         'number was not dialed again: this is that call.')
        # The shape of a first answer, as the call is now.
        self.assertEqual(set(first) - set(again), set())
        self.assertEqual((again['status'], again['brief']), ('in_progress', first['brief']))
        # One call on the line and in the list, checked and held for once.
        self.assertEqual((list(self.phone.contexts), self.calls()), ([first['id']], [first['id']]))
        self.assertEqual(self.asked, [PRECHECK, STARTED])
        # Only this answer says it, not the call itself.
        self.assertNotIn('alreadyStarted', self.service.get(first['id'], owner='local'))

    async def test_another_brief_to_the_number_is_refused_with_the_call_to_follow(self):
        first = await self.live(brief())
        refusal = await self.refused(brief(objective='Ask about parking'))
        self.assertEqual((refusal.status, refusal.code), (409, 'call_in_progress'))
        self.assertEqual(refusal.details, {'callId': first['id'], 'callStatus': 'in_progress'})
        for said in (first['id'], 'wait_for_call', 'send_call_instruction', 'once that call has ended'):
            self.assertIn(said, refusal.message)
        self.assertNotIn('4155550142', refusal.message)
        self.assertEqual((self.calls(), self.asked), ([first['id']], [PRECHECK, STARTED]))

    async def test_every_step_of_a_call_counts_until_it_ends(self):
        self.phone.script = []
        record = await self.live(brief(), 'connecting')
        context = self.phone.contexts[record['id']]
        for status in ('connecting', 'ringing', 'in_progress'):
            context.set_status(status)
            with self.subTest(status=status):
                self.assertEqual((await self.service.create(brief()))['id'], record['id'])
                self.assertEqual((await self.refused(brief(objective='Other'))).details['callStatus'], status)
        context.set_hold({'onHold': True, 'seconds': 40, 'times': 1})
        self.assertIs((await self.service.create(brief()))['hold']['onHold'], True)

    async def test_another_number_or_channel_goes_ahead(self):
        await self.live(brief())
        await self.live(brief(to='+14155550143'))
        await self.live(meeting())
        self.assertEqual(len(self.calls()), 3)

    async def test_calling_again_once_it_ended_is_a_new_call(self):
        self.phone.end_reason, self.phone.transcript = 'no_answer', []
        first = await self.live(brief())
        self.assertEqual((await self.finish(first))['endReason'], 'no_answer')
        second = await self.live(brief())
        self.assertNotEqual(second['id'], first['id'])
        self.assertNotIn('alreadyStarted', second)
        await self.finish(second)
        # So is one after a call the line could not place, or the hooks refused as it started.
        self.phone.fail = RuntimeError('dial failed')
        failed = await self.service.create(brief())
        self.assertEqual((await self.service.wait(failed['id'], timeout=5, owner='local'))['status'], 'failed')
        self.phone.fail = None

        def no_credit(owner, record):
            raise CallRefused('insufficient_credit', 'Add credit to call.', status=402)
        self.h.hooks.call_started = no_credit
        self.assertEqual((await self.refused(brief())).code, 'insufficient_credit')
        self.h.hooks.call_started = lambda owner, record: None
        self.assertNotIn('alreadyStarted', await self.live(brief()))

    async def test_while_the_result_is_written_only_the_same_request_is_that_call(self):
        writing, summarize = asyncio.Event(), self.h.summarizer.summarize

        async def slow(*args, **kwargs):
            await writing.wait()
            return await summarize(*args, **kwargs)
        self.h.summarizer.summarize = slow
        first = await self.live(brief())
        self.phone.proceed.set()
        await settle(lambda: self.h.store.get(first['id'])['status'] == 'summarizing')
        self.assertEqual((await self.service.create(brief()))['id'], first['id'])
        # The conversation is over, so the number is free for something else.
        self.phone.proceed = asyncio.Event()
        other = await self.live(brief(objective='Ask about parking'))
        self.assertNotEqual(other['id'], first['id'])
        # Each request still finds its own call.
        self.assertEqual((await self.service.create(brief()))['id'], first['id'])
        self.assertEqual((await self.service.create(brief(objective='Ask about parking')))['id'], other['id'])
        self.assertEqual((await self.refused(brief(objective='A third'))).details['callId'], other['id'])
        writing.set()

    async def test_a_call_nobody_will_finish_blocks_nothing(self):
        """Something unexpected while the result is saved leaves the record open for good."""
        def broken(record, result):
            raise OSError('No space left on device')
        honor, self.service._honor_do_not_call = self.service._honor_do_not_call, broken
        stuck = await self.live(brief())
        self.phone.proceed.set()
        await settle(lambda: stuck['id'] not in self.service._call_tasks)
        self.assertEqual(self.h.store.get(stuck['id'])['status'], 'summarizing')
        self.service._honor_do_not_call, self.phone.proceed = honor, asyncio.Event()
        again = await self.live(brief())
        self.assertNotEqual(again['id'], stuck['id'])
        self.assertNotIn('alreadyStarted', again)

    async def test_the_default_length_may_come_out_differently_the_second_time(self):
        minutes = iter((10, 4, 4))
        defaults = self.h.hooks.brief_defaults
        self.h.hooks.brief_defaults = lambda owner, payload: dict(
            defaults(owner, payload), maxMinutes=next(minutes))
        first = await self.live(brief())
        self.assertEqual((await self.service.create(brief()))['id'], first['id'])
        self.assertEqual((await self.refused(brief(maxMinutes=4))).code, 'call_in_progress')

    async def test_an_incoming_call_is_in_nobodys_way(self):
        caller = CallBrief.from_dict(brief())
        incoming = await self.service.create_inbound(caller, 'local', self.phone.start)
        await settle(lambda: incoming['id'] in self.phone.contexts)
        out = await self.live(brief())
        self.assertNotEqual(out['id'], incoming['id'])
        self.assertNotIn('alreadyStarted', out)
        # Nor is it held up by a call to the same number.
        second = await self.service.create_inbound(caller, 'local', self.phone.start)
        self.assertNotIn(second['id'], (incoming['id'], out['id']))

    async def test_the_check_says_what_start_call_would_do(self):
        first = await self.live(brief())
        self.asked.clear()
        same = await self.service.check(brief())
        self.assertEqual((same['ok'], same['problems']), (True, []))
        self.assertIn(first['id'], same['warnings'][0])
        self.assertIn('start_call would answer with that call', same['warnings'][0])
        other = await self.service.check(brief(objective='Ask about parking'))
        refusal = await self.refused(brief(objective='Ask about parking'))
        self.assertEqual((other['ok'], other['problems']), (False, [refusal.message]))
        self.assertEqual(self.asked, [])
        self.assertIs((await self.service.check(brief(to='+14155550143')))['ok'], True)
        self.assertEqual(self.asked, [PRECHECK])

    async def test_it_is_logged_without_the_number_or_the_brief(self):
        first = await self.live(brief())
        with self.assertLogs('smitline.calls', 'INFO') as logs:
            await self.service.create(brief())
            await self.refused(brief(objective='Ask about parking'))
        (said, fields), (refused, why) = [(record.getMessage(), ops_log.fields_of(record))
                                          for record in logs.records]
        self.assertEqual(said, 'call already started')
        self.assertEqual({key: fields[key] for key in ('callId', 'owner', 'channel', 'status')},
                         {'callId': first['id'], 'owner': 'local', 'channel': 'phone',
                          'status': 'in_progress'})
        self.assertIsInstance(fields['seconds'], int)
        self.assertEqual((refused, why['code'], why['callId']),
                         ('call refused', 'call_in_progress', first['id']))
        self.assertNotRegex(json.dumps([fields, why]), '4155550142|Book a table|parking|Robin')


class TheSameMeetingTwiceTests(CallsOnce):
    async def test_one_smitline_in_a_meeting_whatever_the_link_carries(self):
        first = await self.live(meeting('https://us05web.zoom.us/j/123456789?pwd=abc'))
        again = await self.service.create(meeting('https://zoom.us/j/123456789?pwd=def&utm_source=mail'))
        self.assertEqual((again['id'], again['alreadyStarted']), (first['id'], True))
        self.assertIn('did not join the meeting again', again['notice'])
        self.assertEqual(again['brief']['to'], first['brief']['to'])
        refusal = await self.refused(meeting('https://zoom.us/j/123456789', objective='Take notes'))
        self.assertEqual((refusal.status, refusal.code, refusal.details['callId']),
                         (409, 'call_in_progress', first['id']))
        self.assertIn('already on a call for this meeting', refusal.message)
        # Coming in by phone as well would be a second Smitline in it.
        by_phone = await self.refused(meeting('+14388097799,,123456789#'))
        self.assertEqual(by_phone.details['callId'], first['id'])
        await self.live(meeting('https://zoom.us/j/987654321'))
        self.assertEqual((len(self.meetings.contexts), len(self.calls())), (2, 2))

    async def test_the_same_request_for_a_new_room_is_the_same_room(self):
        first = await self.live(meeting('new', maxMinutes=30))
        again = await self.service.create(meeting('new', maxMinutes=30))
        self.assertEqual((again['id'], again['brief']['to'], again['alreadyStarted']),
                         (first['id'], self.rooms[0], True))
        self.assertIn('no second room was opened', again['notice'])
        self.assertEqual(len(self.rooms), 1)

    async def test_two_different_rooms_at_once_stay_possible(self):
        first = await self.live(meeting('new'))
        for other in (meeting('new', objective='Plan the launch'), meeting('new', maxMinutes=15)):
            second = await self.live(other)
            self.assertNotEqual(second['id'], first['id'])
            self.assertNotIn('alreadyStarted', second)
        self.assertEqual(len(self.rooms), 3)

    async def test_the_same_room_request_much_later_or_once_it_ended_opens_another(self):
        first = await self.live(meeting('new'))
        self.h.store.update(first['id'], createdAt=(
            datetime.now(timezone.utc) - timedelta(seconds=NEW_ROOM_REPEAT_SECONDS + 5)).isoformat())
        second = await self.live(meeting('new'))
        self.assertNotEqual(second['id'], first['id'])
        self.meetings.proceed.set()
        for record in (first, second):
            await self.service.wait(record['id'], timeout=5, owner='local')
        self.meetings.proceed = asyncio.Event()
        third = await self.live(meeting('new'))
        self.assertNotIn(third['id'], (first['id'], second['id']))
        self.assertEqual(len(self.rooms), 3)

    async def test_joining_a_room_smitline_opened_is_joining_it_twice(self):
        first = await self.live(meeting('new'))
        self.assertEqual((await self.service.create(meeting(self.rooms[0])))['id'], first['id'])
        refusal = await self.refused(meeting(self.rooms[0], objective='Take notes'))
        self.assertEqual(refusal.details['callId'], first['id'])


class AtTheSameMomentTests(CallsOnce):
    """Two requests together, or a second while the first is being set up: one call."""

    def slowly(self, name, hook=None):
        """Make a hook wait for a gate, as one does that asks a hosted service; returns the gate."""
        gate, original = asyncio.Event(), hook or getattr(self.h.hooks, name)

        async def slow(*args):
            await gate.wait()
            return original(*args)
        setattr(self.h.hooks, name, slow)
        return gate

    async def test_twenty_at_once_are_one_call(self):
        for slow, number in ((None, '+14155550160'), (PRECHECK, '+14155550161'), (STARTED, '+14155550162')):
            with self.subTest(slow=slow):
                dialed = len(self.phone.contexts)
                gate = self.slowly(slow) if slow else None
                requests = [asyncio.create_task(self.service.create(brief(to=number))) for _ in range(20)]
                await asyncio.sleep(0.05)
                if gate:
                    self.assertFalse(any(request.done() for request in requests))
                    gate.set()
                answers = await asyncio.wait_for(asyncio.gather(*requests), 5)
                self.assertEqual(len({answer['id'] for answer in answers}), 1)
                self.assertEqual([bool(answer.get('alreadyStarted')) for answer in answers].count(False), 1)
                await settle(lambda: len(self.phone.contexts) > dialed)
                self.assertEqual(len(self.phone.contexts), dialed + 1)
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(self.service._starting, {})

    async def test_different_briefs_at_once_are_one_call_and_refusals(self):
        gate = self.slowly(STARTED)
        requests = [asyncio.create_task(self.service.create(brief(objective=f'Ask {index}')))
                    for index in range(6)]
        await asyncio.sleep(0.05)
        gate.set()
        answers = await asyncio.gather(*requests, return_exceptions=True)
        placed = [answer for answer in answers if isinstance(answer, dict)]
        self.assertEqual(len(placed), 1)
        self.assertEqual([(answer.code, answer.details['callId']) for answer in answers
                          if isinstance(answer, CallError)], [('call_in_progress', placed[0]['id'])] * 5)
        self.assertEqual(len(self.calls()), 1)

    async def test_a_room_is_opened_and_a_meeting_joined_once(self):
        for payload in (meeting('new'), meeting()):
            gate = self.slowly(STARTED)
            requests = [asyncio.create_task(self.service.create(dict(payload))) for _ in range(8)]
            await asyncio.sleep(0.05)
            gate.set()
            answers = await asyncio.gather(*requests)
            self.assertEqual(len({answer['id'] for answer in answers}), 1)
        self.assertEqual((len(self.rooms), len(self.calls())), (1, 2))

    async def test_when_the_first_gets_no_call_the_next_has_its_turn(self):
        tries = []

        def refuse_twice(owner, call):
            tries.append(call.to)
            if len(tries) <= 2:
                raise CallRefused('service_unavailable', 'Try again in a minute.', status=503)
        gate = self.slowly(PRECHECK, refuse_twice)
        requests = [asyncio.create_task(self.service.create(brief())) for _ in range(6)]
        await asyncio.sleep(0.05)
        gate.set()
        answers = await asyncio.wait_for(asyncio.gather(*requests, return_exceptions=True), 5)
        self.assertEqual([answer.code for answer in answers if isinstance(answer, CallError)],
                         ['service_unavailable'] * 2)
        placed = [answer for answer in answers if isinstance(answer, dict)]
        self.assertEqual((len(placed), len({answer['id'] for answer in placed}), len(tries)), (4, 1, 3))
        self.assertEqual((len(self.calls()), self.service._starting), (1, {}))

    async def test_a_request_waits_only_so_long_for_its_turn(self):
        """Its app has given up by then, so no call is placed for it later."""
        gate = self.slowly(PRECHECK)
        first = asyncio.create_task(self.service.create(brief()))
        await asyncio.sleep(0.05)
        with patch('call_service.SETUP_WAIT_SECONDS', 0.05):
            for payload in (brief(), brief(objective='Ask about parking')):
                refusal = await asyncio.wait_for(self.refused(payload), 5)
                self.assertEqual((refusal.status, refusal.code), (503, 'call_start_failed'))
                self.assertIn('still being set up, so this one was not placed', refusal.message)
        self.assertEqual(self.calls(), [])
        gate.set()
        placed = await first
        self.assertEqual((await self.service.create(brief()))['id'], placed['id'])
        self.assertEqual(self.calls(), [placed['id']])

    async def test_the_turns_before_it_share_that_time(self):
        tries = []

        async def failing(owner, call):
            tries.append(call.to)
            await asyncio.sleep(0.04)
            raise CallRefused('service_unavailable', 'Try again in a minute.', status=503)
        self.h.hooks.precheck = failing
        with patch('call_service.SETUP_WAIT_SECONDS', 0.1):
            answers = await asyncio.wait_for(asyncio.gather(
                *(self.service.create(brief()) for _ in range(10)), return_exceptions=True), 5)
        codes = [answer.code for answer in answers]
        self.assertLessEqual(len(tries), 3)  # the turns that began within the time
        self.assertEqual((codes.count('service_unavailable'), codes.count('call_start_failed')),
                         (len(tries), 10 - len(tries)))
        self.assertEqual((self.calls(), self.service._starting), ([], {}))

    async def test_a_setup_cut_off_leaves_the_number_free(self):
        gate = self.slowly(PRECHECK)
        first = asyncio.create_task(self.service.create(brief()))
        waiting = asyncio.create_task(self.service.create(brief()))
        await asyncio.sleep(0.05)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        gate.set()
        answer = await asyncio.wait_for(waiting, 5)
        self.assertNotIn('alreadyStarted', answer)
        self.assertEqual((self.calls(), self.service._starting), ([answer['id']], {}))


class OwnersAndRestartsTests(CallsOnce):
    async def test_owners_never_meet_each_others_calls(self):
        async def owner_for(request):
            return request
        self.h.hooks.owner_for = owner_for
        gate = asyncio.Event()

        async def slow(owner, call):
            await gate.wait()
        self.h.hooks.precheck = slow
        requests = [asyncio.create_task(self.service.create(brief(), request=owner))
                    for owner in ('acct_a', 'acct_b') for _ in range(3)]
        await asyncio.sleep(0.05)
        gate.set()
        answers = await asyncio.gather(*requests)
        ids = {owner: {answer['id'] for answer in answers if answer['owner'] == owner}
               for owner in ('acct_a', 'acct_b')}
        self.assertEqual([len(found) for found in ids.values()], [1, 1])
        self.assertNotEqual(ids['acct_a'], ids['acct_b'])
        with self.assertRaises(CallError) as caught:
            await self.service.create(brief(objective='Other'), request='acct_b')
        self.assertEqual({caught.exception.details['callId']}, ids['acct_b'])
        # A third account, with no call of its own, is not told of either.
        checked = await self.service.check(brief(), request='acct_c')
        self.assertEqual((checked['ok'], checked['warnings']), (True, []))
        self.assertNotIn('alreadyStarted', await self.service.create(brief(), request='acct_c'))

    def left_open(self, payload, **fields):
        """The record of a call the last daemon was on when it stopped without a word."""
        now = self.h.store.now()
        return self.h.store.create({
            'version': 1, 'id': new_call_id(), 'owner': 'local', 'channel': payload['channel'],
            'direction': 'outbound', 'status': 'in_progress',
            'brief': CallBrief.from_dict(payload).to_dict(), 'createdAt': now, 'updatedAt': now,
            'line': {}, 'result': None, 'usage': {}, **fields})

    async def test_a_crash_leaves_no_number_blocked(self):
        left = self.left_open(brief())
        self.service.reconcile()  # what every daemon does as it starts
        self.assertEqual(self.h.store.get(left['id'])['status'], 'failed')
        self.assertNotIn('alreadyStarted', await self.live(brief()))

    async def test_a_meeting_followed_again_after_a_restart_still_counts(self):
        ending = asyncio.Event()

        async def running(meeting_id, owner):
            return True

        async def resume(context, meeting_id, *, live_for=None):
            await ending.wait()
            await context.finish('meeting_ended', usage={'voiceSeconds': 5})
        self.meetings.running, self.meetings.resume = running, resume
        joined = self.left_open(meeting(), line={'meetingId': 'mtg-1'})
        room = 'https://smitline.daily.co/Before'
        opened = self.left_open(meeting(room, objective='Plan the launch'), line={'meetingId': 'mtg-2'})
        self.h.store.append_event(opened['id'], 'call.room_created', meetingUrl=room)
        self.service.reconcile()
        self.assertEqual(sorted(await self.service.resume_meetings()), sorted([joined['id'], opened['id']]))
        self.assertEqual((await self.service.create(meeting()))['id'], joined['id'])
        self.assertEqual((await self.refused(meeting(objective='Take notes'))).details['callId'], joined['id'])
        # The app whose answer the restart cut off asks for its room again.
        again = await self.service.create(meeting('new', objective='Plan the launch'))
        self.assertEqual((again['id'], self.rooms), (opened['id'], []))
        ending.set()
        await self.service.wait(joined['id'], timeout=5, owner='local')
        self.assertNotIn('alreadyStarted', await self.live(meeting()))


class AsTheDaemonServes(TestServer):
    """aiohttp's test server cuts a request off when its client goes away. The daemon's does not
    (web.run_app): a start_call whose app gave up waiting is still placed."""

    async def _make_runner(self, **kwargs):
        return await super()._make_runner(**dict(kwargs, handler_cancellation=False))


class ApiTests(CallsOnce):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        app = create_app(root=Path(self.temp.name) / 'daemon', auth_token='launch-token',
                         call_service=self.service,
                         api_tokens=ApiTokenStore(Path(self.temp.name) / 'api-tokens.json'))
        self.client = TestClient(AsTheDaemonServes(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = {'Authorization': 'Bearer launch-token'}

    async def post(self, payload):
        response = await self.client.post('/v1/calls', json=payload, headers=self.auth)
        return response.status, await response.json()

    async def test_created_once_then_found(self):
        status, first = await self.post(brief())
        self.assertEqual((status, first.get('alreadyStarted')), (201, None))
        status, again = await self.post(brief())
        self.assertEqual((status, again['id'], again['alreadyStarted']), (200, first['id'], True))
        status, refused = await self.post(brief(objective='Ask about parking'))
        error = refused['error']
        self.assertEqual((status, error['code'], error['callId']), (409, 'call_in_progress', first['id']))
        listed = await (await self.client.get('/v1/calls', headers=self.auth)).json()
        self.assertEqual([call['id'] for call in listed['calls']], [first['id']])
        self.assertNotIn('alreadyStarted', listed['calls'][0])

    async def test_an_app_that_gave_up_waiting_and_asks_again_gets_the_call_it_started(self):
        """How one request becomes two calls: its answer comes too late, and the app sends it again."""
        arrived, gate, precheck = asyncio.Event(), asyncio.Event(), self.h.hooks.precheck

        async def slow(owner, call):
            arrived.set()
            await gate.wait()
            return precheck(owner, call)
        self.h.hooks.precheck = slow
        waiting = asyncio.create_task(self.post(brief()))
        await asyncio.wait_for(arrived.wait(), 5)
        waiting.cancel()  # the app closes its connection
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        retries = [asyncio.create_task(self.post(brief())) for _ in range(3)]
        await asyncio.sleep(0.1)
        gate.set()
        answers = await asyncio.wait_for(asyncio.gather(*retries), 5)
        self.assertEqual([status for status, _ in answers], [200, 200, 200])
        self.assertEqual(len({call['id'] for _, call in answers}), 1)
        self.assertEqual((len(self.phone.contexts), len(self.calls())), (1, 1))


if __name__ == '__main__':
    unittest.main()
