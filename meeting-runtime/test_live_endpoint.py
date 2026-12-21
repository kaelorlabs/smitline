"""SMITLINE_LIVE_URL and SMITLINE_LIVE_API_KEY: a phone call's voice session can use another
endpoint that speaks the GPT-Live protocol. Unset keeps OpenAI. A custom address needs its own
key and a wss:// scheme, so the OpenAI key is never sent to another host; otherwise the setting
is ignored with a warning."""
import asyncio
import tempfile
import unittest

from test_phone import ENV, FakeLive, PhoneHarness
from voice_core import LIVE_URL, LiveSession, live_endpoint

OTHER = 'wss://voice.example.test/realtime?model=gpt-live-1.1'


class LiveEndpointTests(unittest.TestCase):
    def test_unset_keeps_openai(self):
        self.assertIsNone(live_endpoint({}))
        self.assertIsNone(live_endpoint({'SMITLINE_LIVE_URL': '  ', 'SMITLINE_LIVE_API_KEY': 'k'}))

    def test_a_wss_address_with_its_own_key_is_used(self):
        env = {'SMITLINE_LIVE_URL': f' {OTHER} ', 'SMITLINE_LIVE_API_KEY': ' other-key '}
        self.assertEqual(live_endpoint(env), {'url': OTHER, 'apiKey': 'other-key'})

    def test_an_address_without_its_own_key_is_ignored(self):
        for key in (None, '', '  '):
            env = {'SMITLINE_LIVE_URL': OTHER, 'OPENAI_API_KEY': 'sk-openai'}
            if key is not None:
                env['SMITLINE_LIVE_API_KEY'] = key
            with self.subTest(key=key), self.assertLogs('colleague.voice', 'WARNING') as logged:
                self.assertIsNone(live_endpoint(env))
            self.assertIn('SMITLINE_LIVE_API_KEY', logged.output[0])
            self.assertNotIn('sk-openai', logged.output[0])

    def test_an_address_that_is_not_wss_is_ignored(self):
        for url in ('ws://voice.example.test/realtime', 'https://voice.example.test/realtime',
                    'voice.example.test/realtime', 'wss://'):
            env = {'SMITLINE_LIVE_URL': url, 'SMITLINE_LIVE_API_KEY': 'other-key'}
            with self.subTest(url=url), self.assertLogs('colleague.voice', 'WARNING') as logged:
                self.assertIsNone(live_endpoint(env))
            self.assertIn('wss://', logged.output[0])
            self.assertNotIn('other-key', logged.output[0])

    def test_the_default_session_address_is_openai(self):
        self.assertEqual(LiveSession('k', {}).url, LIVE_URL)
        self.assertEqual(LiveSession('k', {}, url=OTHER).url, OTHER)


class RecordingLive(FakeLive):
    """Takes what the phone line's live factory is given, including a custom address."""
    seen = []

    def __init__(self, key, config, url=LIVE_URL):
        super().__init__(key, config)
        self.url = url
        RecordingLive.seen.append((key, url))


class PhoneEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        RecordingLive.seen = []
        self.h = PhoneHarness(self.temp.name)
        self.h.line.live_factory = RecordingLive

    async def asyncTearDown(self):
        await self.h.service.shutdown()
        self.temp.cleanup()

    async def call(self):
        record, session = await self.h.dial()
        ws, live, task = await self.h.connect(record, session)
        ws.push({'event': 'stop'})
        await asyncio.wait_for(task, 3)
        return live

    async def test_a_call_uses_openai_and_its_key_by_default(self):
        live = await self.call()
        self.assertEqual(RecordingLive.seen, [(ENV['OPENAI_API_KEY'], LIVE_URL)])
        self.assertEqual(live.url, LIVE_URL)

    async def test_a_call_uses_the_other_endpoint_and_only_its_key(self):
        self.h.env.update(SMITLINE_LIVE_URL=OTHER, SMITLINE_LIVE_API_KEY='other-key')
        await self.call()
        self.assertEqual(RecordingLive.seen, [('other-key', OTHER)])

    async def test_a_refused_setting_leaves_the_call_on_openai(self):
        self.h.env['SMITLINE_LIVE_URL'] = OTHER  # no key of its own
        with self.assertLogs('colleague.voice', 'WARNING'):
            await self.call()
        self.assertEqual(RecordingLive.seen, [(ENV['OPENAI_API_KEY'], LIVE_URL)])


if __name__ == '__main__':
    unittest.main()
