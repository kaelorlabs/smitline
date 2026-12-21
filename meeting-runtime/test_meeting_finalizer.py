import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from agent_sessions import MeetingSession
from call_record import CallRecord
from handoff_builder import build_meeting_handoff, handoff_id_for
from meeting_finalizer import MeetingFinalizer, archive_dir, load_finalization, meeting_transcript
from test_schemas import meeting_session_payload


def session(**overrides):
    return MeetingSession.from_dict(meeting_session_payload(**overrides))


class FakeRecord:
    def __init__(self, session, handoff=None):
        self.session = session
        self.handoff = handoff


class FakeMeetings:
    def __init__(self):
        self.records = {}

    def get(self, meeting_id):
        return self.records.get(meeting_id)


class FakeDaemon:
    def __init__(self):
        self.handoffs = []
        self.meetings = FakeMeetings()

    def store_handoff(self, handoff):
        self.handoffs.append(handoff)
        record = self.meetings.records.get(handoff.meeting_id)
        if record is None:
            record = FakeRecord(session(id=handoff.meeting_id))
            self.meetings.records[handoff.meeting_id] = record
        record.handoff = handoff
        return handoff


class MeetingFinalizerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.runtime = Path(self.temporary.name) / 'meeting-runtime'
        self.runtime.mkdir()
        self.recordings = self.runtime / 'recordings'
        self.recordings.mkdir()
        self.daemon = FakeDaemon()

    async def asyncTearDown(self):
        self.temporary.cleanup()

    def _archive(self, meeting):
        archive = CallRecord(self.recordings, meeting_id=meeting.id)
        archive.transcript('meeting', 'What is the release risk?', False, start_ms=0, end_ms=1200)
        archive.transcript('agent', 'The main risk is the late API change.', False,
                           start_ms=1300, end_ms=2400)
        archive.close(end_reason='finished', stage='finished')
        return archive

    async def test_builder_is_deterministic_and_does_not_fabricate(self):
        meeting = session()
        archive = self._archive(meeting)
        newer = CallRecord(self.recordings)
        newer.transcript('meeting', 'newest directory must be ignored', False)
        handoff = build_meeting_handoff(archive, meeting, reason='finished', partial=False)
        self.assertEqual(handoff.handoff_id, handoff_id_for(meeting.id))
        self.assertEqual(handoff.decisions, ())
        self.assertEqual(handoff.action_items, ())
        self.assertEqual(handoff.requirements, ())
        self.assertEqual(handoff.unresolved_questions, (
            'How should MeetingState be represented?',
        ))
        self.assertIn('meeting-runtime/bridge.py', handoff.files_discussed)
        self.assertEqual(handoff.work_performed, ())
        self.assertEqual(handoff.artifacts, ())
        self.assertIn('2 transcript entries', handoff.summary)
        self.assertEqual(handoff.archive_path, meeting.id)
        payload = handoff.to_dict()
        for removed in ('git', 'permissions', 'approvals'):
            self.assertNotIn(removed, payload)
        self.assertNotEqual(newer.directory.name, meeting.id)
        self.assertEqual(archive_dir(self.runtime, meeting.id).name, meeting.id)

    async def test_the_handoff_says_how_the_join_was_refused(self):
        meeting = session()
        archive = CallRecord(self.recordings, meeting_id=meeting.id)
        archive.event('stage', stage='joining')
        archive.event('join_refused', refusal='made_up')  # not a known kind: never passed on
        archive.event('join_refused', refusal='guest_refused')
        archive.close(end_reason='authentication_required', stage='authentication_required')
        handoff = build_meeting_handoff(archive, meeting, reason='authentication_required', partial=True)
        self.assertEqual(handoff.join_refused, 'guest_refused')
        self.assertIsNone(handoff.participants)
        self.assertEqual(handoff.to_dict()['joinRefused'], 'guest_refused')
        # A meeting that got in says nothing of a refusal.
        other = session(id='mtg-other0001')
        self.assertIsNone(build_meeting_handoff(self._archive(other), other, reason='finished').join_refused)

    async def test_the_handoff_says_who_the_meeting_showed(self):
        meeting = session()
        archive = CallRecord(self.recordings, meeting_id=meeting.id)
        # What bridge.py records: the participant list's names (the others), its count (everyone,
        # Smitline included), and the names the meeting shows on what people said.
        archive.event('participant_count', count=2)
        archive.event('participants', count=1, names=['Ana Diaz'])
        archive.event('participant_count', count=4)
        archive.event('participants', count=2, names=['Ana Diaz', ' Ben\n Okafor\x07 '])
        archive.event('participant_count', count=True)  # not a count
        archive.transcript('meeting', 'Hi all.', False, name='Chen Wu')
        archive.transcript('meeting', 'Hello?', False)
        archive.transcript('agent', 'Hello, I am here for Ada.', False)
        archive.close(end_reason='left_asked_to_leave', stage='finished')
        handoff = build_meeting_handoff(archive, meeting, reason='left_asked_to_leave')
        self.assertEqual(handoff.participants.count, 3)
        self.assertEqual(handoff.participants.names, ('Ana Diaz', 'Ben Okafor', 'Chen Wu'))
        # What the builder wrote reads back as a valid handoff.
        from meeting_handoff import MeetingHandoff
        self.assertEqual(MeetingHandoff.from_dict(handoff.to_dict()).to_dict(), handoff.to_dict())
        # Only Smitline counted: nobody else to name.
        alone = session(id='mtg-alone000001')
        record = CallRecord(self.recordings, meeting_id=alone.id)
        record.event('participant_count', count=1)
        record.close(end_reason='alone_in_meeting', stage='finished')
        self.assertIsNone(build_meeting_handoff(record, alone, reason='alone_in_meeting').participants)

    async def test_handoff_is_stored_once(self):
        meeting = session()
        self._archive(meeting)
        self.daemon.meetings.records[meeting.id] = FakeRecord(meeting)
        finalizer = MeetingFinalizer(self.runtime, daemon=self.daemon)
        first = await finalizer.complete(meeting, reason='finished', partial=False)
        second = await finalizer.complete(meeting, reason='finished', partial=False)
        self.assertEqual(first['status'], 'ready')
        self.assertEqual(second['status'], 'ready')
        self.assertTrue(second.get('idempotent'))
        self.assertEqual(len(self.daemon.handoffs), 1)
        self.assertEqual(load_finalization(archive_dir(self.runtime, meeting.id))['status'], 'ready')

    async def test_partial_handoff_without_a_daemon_stays_local(self):
        meeting = session()
        self._archive(meeting)
        result = await MeetingFinalizer(self.runtime).complete(
            meeting, reason='cancelled', partial=True)
        self.assertEqual(result['status'], 'ready')
        self.assertTrue(result['handoff'].partial)
        stored = json.loads((archive_dir(self.runtime, meeting.id) / 'handoff.json').read_text())
        self.assertEqual(stored['endReason'], 'cancelled')

    async def test_a_handoff_written_before_the_upgrade_still_loads(self):
        meeting = session()
        directory = archive_dir(self.runtime, meeting.id)
        directory.mkdir(parents=True)
        legacy = build_meeting_handoff(
            self._archive(meeting), meeting, reason='finished').to_dict()
        legacy.update(permissions={'workspace': 'none'}, approvals=[], git={'branch': 'main'})
        (directory / 'handoff.json').write_text(json.dumps(legacy), encoding='utf-8')
        handoff = MeetingFinalizer(self.runtime).persist_local(meeting, reason='finished')
        self.assertEqual(handoff.handoff_id, handoff_id_for(meeting.id))

    async def test_corrupt_and_secret_handoff_are_rejected(self):
        meeting = session()
        directory = archive_dir(self.runtime, meeting.id)
        directory.mkdir(parents=True)
        (directory / 'handoff.json').write_text('{not-json', encoding='utf-8')
        with self.assertRaises(ValueError):
            MeetingFinalizer(self.runtime).persist_local(meeting, reason='ended')
        (directory / 'handoff.json').write_text(
            json.dumps({'version': 1, 'apiKey': 'sk-secret', 'meetingId': meeting.id}),
            encoding='utf-8')
        with self.assertRaises(ValueError):
            MeetingFinalizer(self.runtime).persist_local(meeting, reason='ended')



class MeetingTranscriptTests(unittest.TestCase):
    def test_pieces_from_one_side_join_into_lines(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = archive_dir(temp, 'mtg-3551117e1f72b1f5')
            directory.mkdir(parents=True)
            events = [
                {'type': 'meeting.joined'},
                {'type': 'transcript', 'speaker': 'meeting', 'text': ' Yep'},
                {'type': 'transcript', 'speaker': 'agent', 'text': ' Hi everyone'},
                {'type': 'transcript', 'speaker': 'agent', 'text': ','},
                {'type': 'transcript', 'speaker': 'agent', 'text': " I'm Robin's AI assistant."},
                {'type': 'transcript', 'speaker': 'meeting', 'text': '   '},
                {'type': 'transcript', 'speaker': 'meeting', 'text': ' Two PRs works.'},
            ]
            (directory / 'events.jsonl').write_text(
                '\n'.join(json.dumps(event) for event in events) + '\nnot json\n', encoding='utf-8')
            self.assertEqual(meeting_transcript(temp, 'mtg-3551117e1f72b1f5'), [
                {'speaker': 'meeting', 'text': 'Yep'},
                {'speaker': 'agent', 'text': "Hi everyone, I'm Robin's AI assistant."},
                {'speaker': 'meeting', 'text': 'Two PRs works.'},
            ])
            # No archive: no transcript, rather than an error.
            self.assertEqual(meeting_transcript(temp, 'mtg-0000000000000000'), [])

    def test_backend_steps_come_from_the_archive_s_usage_whatever_is_in_it(self):
        from meeting_finalizer import meeting_backend_steps
        meeting = 'mtg-3551117e1f72b1f5'
        step = {'at': '2026-12-17T20:53:20.000Z', 'ms': 900, 'status': 'completed', 'tools': ['leave_meeting']}
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(meeting_backend_steps(temp, meeting), [])    # no archive
            folder = archive_dir(temp, meeting)
            folder.mkdir(parents=True)
            for body, found in (({'endedAt': 'x', 'usage': {'backendSteps': [dict(step, words='Hi')]}}, [step]),
                                ({'endedAt': 'x', 'usage': {'usageSeconds': 3}}, []), ({'usage': 'none'}, []), ([], [])):
                (folder / 'usage.json').write_text(json.dumps(body))
                self.assertEqual(meeting_backend_steps(temp, meeting), found)
            (folder / 'usage.json').write_text('{"usage": ')
            self.assertEqual(meeting_backend_steps(temp, meeting), [])


if __name__ == '__main__':
    unittest.main()
