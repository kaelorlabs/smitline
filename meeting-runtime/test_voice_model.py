"""The GPT-Live model: gpt-live-1.1 by default, SMITLINE_VOICE_MODEL for another one Smitline
prices, the same model on every channel, and each call's cost priced by the model it used.

OpenAI deprecated gpt-live-1 on 2026-12-01 and shuts it down on 2027-06-01 (its deprecations
page); gpt-live-1.1 takes the same session configuration, events and price."""
import unittest
from types import SimpleNamespace

import bridge
import dial_in
from call_brief import CallBrief
from call_costs import VOICE_PER_MINUTE, call_cost
from meeting_line import POOL_MEETING_SETTINGS, POOL_OWNER_SETTINGS
from voice_core import LIVE_MODEL, LIVE_MODELS, live_model, session_config


def meeting_record(**usage):
    return {'id': 'call-0123456789abcdef', 'owner': 'local', 'channel': 'meeting',
            'status': 'completed', 'createdAt': '2026-12-12T15:00:00Z', 'usage': usage}


def voice_item(cost):
    return next(item for item in cost['items'] if item['kind'] == 'voice')


class LiveModelTests(unittest.TestCase):
    def test_gpt_live_1_1_is_the_default(self):
        self.assertEqual(LIVE_MODEL, 'gpt-live-1.1')
        self.assertEqual(live_model({}), 'gpt-live-1.1')
        self.assertEqual(live_model({'SMITLINE_VOICE_MODEL': '  '}), 'gpt-live-1.1')
        self.assertEqual(session_config(instructions='Hi.')['model'], 'gpt-live-1.1')

    def test_the_setting_picks_another_gpt_live_model(self):
        self.assertEqual(live_model({'SMITLINE_VOICE_MODEL': 'gpt-live-1'}), 'gpt-live-1')
        self.assertEqual(live_model({'SMITLINE_VOICE_MODEL': ' gpt-live-1.1 '}), 'gpt-live-1.1')
        self.assertEqual(session_config(instructions='Hi.', model='gpt-live-1')['model'], 'gpt-live-1')

    def test_a_model_smitline_has_no_price_for_is_ignored(self):
        for name in ('gpt-realtime-2.1', 'gpt-live-2', 'GPT-LIVE-1.1'):
            with self.subTest(name=name), self.assertLogs('colleague.voice', 'WARNING') as logged:
                self.assertEqual(live_model({'SMITLINE_VOICE_MODEL': name}), 'gpt-live-1.1')
            self.assertIn('Ignoring SMITLINE_VOICE_MODEL', logged.output[0])

    def test_every_model_has_a_price(self):
        self.assertEqual(set(VOICE_PER_MINUTE), set(LIVE_MODELS))
        self.assertEqual(VOICE_PER_MINUTE['gpt-live-1.1'], 0.05)   # OpenAI's pricing page, 2026-12-12
        self.assertEqual(VOICE_PER_MINUTE['gpt-live-1'], 0.05)


class VoiceCostTests(unittest.TestCase):
    def test_the_voice_is_priced_by_the_model_the_call_used(self):
        item = voice_item(call_cost(meeting_record(voiceSeconds=90, voiceModel='gpt-live-1')))
        self.assertEqual((item['model'], item['amount'], item['ratePerMinute']), ('gpt-live-1', 0.075, 0.05))
        item = voice_item(call_cost(meeting_record(voiceSeconds=90, voiceModel='gpt-live-1.1'),
                                    {'SMITLINE_VOICE_MODEL': 'gpt-live-1'}))
        self.assertEqual(item['model'], 'gpt-live-1.1')

    def test_without_a_recorded_model_the_installations_one(self):
        self.assertEqual(voice_item(call_cost(meeting_record(voiceSeconds=60)))['model'], 'gpt-live-1.1')
        item = voice_item(call_cost(meeting_record(voiceSeconds=60), {'SMITLINE_VOICE_MODEL': 'gpt-live-1'}))
        self.assertEqual((item['model'], item['amount']), ('gpt-live-1', 0.05))

    def test_a_voice_model_without_a_price_is_still_charged(self):
        # Smitline Cloud bills what a call cost: a voice left out would cost it the call's biggest part.
        cost = call_cost(meeting_record(voiceSeconds=120, voiceModel='gpt-live-9'))
        item = voice_item(cost)
        self.assertEqual((item['model'], item['amount']), ('gpt-live-9', 0.1))
        self.assertEqual(cost['unpriced'], [])
        self.assertEqual(cost['total'], 0.1)


class MeetingVoiceModelTests(unittest.TestCase):
    def test_a_meeting_joined_by_phone_uses_the_setting(self):
        from test_dial_in import ZOOM_INVITE, ZOOM_LINK, meeting_brief
        settings = {'SMITLINE_VOICE_MODEL': 'gpt-live-1'}
        parsed = CallBrief.from_dict(meeting_brief(to=ZOOM_LINK, dialIn={'invite': ZOOM_INVITE}),
                                     environ=settings)
        self.assertEqual(dial_in.voice_config(parsed, settings)['model'], 'gpt-live-1')
        self.assertEqual(dial_in.voice_config(parsed, {})['model'], 'gpt-live-1.1')

    def test_a_meetings_record_says_which_model_it_used(self):
        from unittest import mock
        from meeting_control import ArchiveDoor
        used = []
        for runtime in (SimpleNamespace(backend_model='gpt-5.6-terra', voice_model='gpt-live-1'),
                        SimpleNamespace(backend_model='gpt-5.6-terra')):
            record = mock.Mock()
            with mock.patch.object(bridge, 'record', record), \
                    mock.patch.object(bridge, 'archive_door', ArchiveDoor()), \
                    mock.patch.object(bridge, 'backend_steps', bridge.BackendSteps()), \
                    mock.patch.object(bridge, 'state', {'stage': 'finished', 'usage_seconds': 61}):
                bridge.close_record(runtime)
            used.append(record.close.call_args.kwargs['usage'])
        self.assertEqual(used, [{'usageSeconds': 61, 'voiceModel': 'gpt-live-1'},
                                {'usageSeconds': 61, 'voiceModel': 'gpt-live-1.1'}])

    def test_a_pool_meeting_gets_the_installations_setting(self):
        # The model is the installation's, like the backend model: one owner cannot pick another.
        self.assertIn('SMITLINE_VOICE_MODEL', POOL_MEETING_SETTINGS)
        self.assertNotIn('SMITLINE_VOICE_MODEL', POOL_OWNER_SETTINGS)


if __name__ == '__main__':
    unittest.main()
