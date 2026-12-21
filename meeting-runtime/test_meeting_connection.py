import asyncio
import tempfile
import unittest
from pathlib import Path
from adapters_base import AuthenticationRequired, Capabilities, GuestRefused, JoinRefused
from meeting_connection import joined_meeting

class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_google_refusing_the_guest_retries_with_the_connected_account(self):
        envs = []
        class Browser:
            def __init__(self, env): self.env = env; envs.append(env.copy())
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def get_page(self): return self.env
        class Adapter:
            platform_id = 'meet'; capabilities = Capabilities()
            signed_in_profile = ('google-connected', 'google')
            def __init__(self, url, page, stop, stage): self.env = page
            async def join(self, *args):
                if 'JOINLY_BROWSER_PROFILE_DIR' not in self.env:
                    raise GuestRefused('Google Meet turned away the guest join')
            async def leave(self): return None
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / 'google-connected').touch()
            state = {}
            async with joined_meeting('https://meet.google.com/aaa-bbbb-ccc', 'Smitline AI', '', {}, asyncio.Event(),
                                      lambda _: None, state, profile_root=root,
                                      browser_factory=Browser, adapter_factory=Adapter):
                self.assertEqual(len(envs), 2)
                self.assertEqual(envs[1]['JOINLY_BROWSER_PROFILE_DIR'], str(root / 'google'))
                self.assertEqual(state['authenticationState'], 'signed_in')
        # Without a connected account the refusal reaches the caller as it is.
        state = {}
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(GuestRefused):
                async with joined_meeting('https://meet.google.com/aaa-bbbb-ccc', 'Smitline AI', '', {}, asyncio.Event(),
                                          lambda _: None, state, profile_root=Path(directory),
                                          browser_factory=Browser, adapter_factory=Adapter):
                    pass
        self.assertEqual(state['authenticationState'], 'required')

    async def test_guest_closed_before_profile_retry_and_profile_never_leaks_to_guest(self):
        trace=[]
        class Browser:
            def __init__(self, env): self.env=env; trace.append(('create',env.copy()))
            async def __aenter__(self): return self
            async def __aexit__(self, *args): trace.append(('close', self.env.copy()))
            async def get_page(self): return self.env
        class Adapter:
            platform_id='teams'; capabilities=Capabilities()
            signed_in_profile=('teams-connected','teams')
            def __init__(self, url,page,stop,stage): self.env=page
            async def join(self, *args):
                if 'JOINLY_BROWSER_PROFILE_DIR' not in self.env: raise AuthenticationRequired()
            async def leave(self): trace.append(('leave', {}))
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); (root/'teams-connected').touch()
            state={}
            async with joined_meeting('https://teams.microsoft.com/meet/123','Colleague','',{'JOINLY_BROWSER_PROFILE_DIR':'must-not-use'},asyncio.Event(),lambda _:None,state,profile_root=root,browser_factory=Browser,adapter_factory=Adapter):
                self.assertEqual([t[0] for t in trace],['create','close','create'])
                self.assertNotIn('JOINLY_BROWSER_PROFILE_DIR',trace[0][1])
                self.assertEqual(trace[2][1]['JOINLY_BROWSER_PROFILE_DIR'],str(root/'teams'))
                self.assertEqual(state['authenticationState'],'signed_in')
            self.assertEqual([t[0] for t in trace][-2:],['leave','close'])

    async def test_camera_feed_installs_before_join_and_does_not_fail_join(self):
        order = []
        class Browser:
            def __init__(self, env): self.env = env
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def get_page(self): return 'page'
        class Adapter:
            platform_id = 'zoom'
            capabilities = Capabilities(camera=True)
            def __init__(self, url, page, stop, stage):
                pass
            async def join(self, *args):
                order.append('join')
            async def leave(self):
                return None
        class Feed:
            async def install(self, page):
                order.append(('install', page))
        state = {}
        async with joined_meeting(
            'https://zoom.us/j/123', 'Colleague', '', {}, asyncio.Event(),
            lambda _: None, state, browser_factory=Browser, adapter_factory=Adapter,
            camera_feed=Feed(),
        ):
            self.assertEqual(order, [('install', 'page'), 'join'])

        class BrokenFeed:
            async def install(self, page):
                raise RuntimeError('getUserMedia patch failed')
        state = {}
        async with joined_meeting(
            'https://zoom.us/j/123', 'Colleague', '', {}, asyncio.Event(),
            lambda _: None, state, browser_factory=Browser, adapter_factory=Adapter,
            camera_feed=BrokenFeed(),
        ):
            self.assertEqual(state.get('cameraState'), 'degraded')
            self.assertEqual(state.get('degradedReason'), 'unconfirmed')

    async def test_google_profile_retry_uses_meet_directory_not_teams(self):
        trace=[]
        class Browser:
            def __init__(self, env): self.env=env; trace.append(('create',env.copy()))
            async def __aenter__(self): return self
            async def __aexit__(self, *args): trace.append(('close', self.env.copy()))
            async def get_page(self): return self.env
        class Adapter:
            platform_id='meet'; capabilities=Capabilities()
            signed_in_profile=('google-connected','google')
            def __init__(self, url,page,stop,stage): self.env=page
            async def join(self, *args):
                if 'JOINLY_BROWSER_PROFILE_DIR' not in self.env: raise AuthenticationRequired()
            async def leave(self): trace.append(('leave', {}))
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); (root/'google-connected').touch(); (root/'teams-connected').touch()
            state={}
            async with joined_meeting('https://meet.google.com/aaa-bbbb-ccc','Colleague','',{'JOINLY_BROWSER_PROFILE_DIR':'must-not-use'},asyncio.Event(),lambda _:None,state,profile_root=root,browser_factory=Browser,adapter_factory=Adapter):
                self.assertEqual([t[0] for t in trace],['create','close','create'])
                self.assertNotIn('JOINLY_BROWSER_PROFILE_DIR',trace[0][1])
                self.assertEqual(trace[2][1]['JOINLY_BROWSER_PROFILE_DIR'],str(root/'google'))
                self.assertEqual(state['authenticationState'],'signed_in')
            self.assertEqual([t[0] for t in trace][-2:],['leave','close'])

    async def test_a_join_that_fails_once_smitline_asked_in_leaves_before_the_browser_closes(self):
        # Zoom may have it in the meeting by then, and shows a frozen tile when the browser just closes.
        class Browser:
            def __init__(self, env): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): trace.append('close')
            async def get_page(self): return 'page'
        class Adapter:
            platform_id = 'zoom'
            capabilities = Capabilities()
            signed_in_profile = None
            def __init__(self, url, page, stop, stage): self.stage = stage
            async def join(self, *args):
                for stage in stages: self.stage(stage)
                if error is asyncio.CancelledError:
                    await asyncio.sleep(60)
                raise error
            async def leave(self): trace.append('leave')
        for stages, error, expected in (
                (('opening_meeting', 'joining'), RuntimeError('still connecting'), ['leave', 'close']),
                (('opening_meeting', 'joining', 'waiting_for_admission'), asyncio.CancelledError, ['leave', 'close']),
                (('opening_meeting',), RuntimeError('no form'), ['close']),                        # never asked in
                (('opening_meeting', 'joining'), JoinRefused('locked', kind='meeting_locked'), ['close'])):  # out already
            with self.subTest(stages=stages, error=error):
                trace, seen, state = [], [], {}
                async def meeting():
                    async with joined_meeting('https://zoom.us/j/123', 'Smitline AI', '', {}, asyncio.Event(), seen.append,
                                              state, browser_factory=Browser, adapter_factory=Adapter):
                        pass
                task = asyncio.create_task(meeting())
                await asyncio.sleep(.05)
                if error is asyncio.CancelledError:
                    task.cancel()
                with self.assertRaises(type(error) if isinstance(error, Exception) else error):
                    await task
                self.assertEqual((trace, seen), (expected, list(stages)))
                self.assertEqual(state.get('leaveState'), 'left' if 'leave' in expected else None)

    async def test_a_failed_leave_unloads_the_meeting_page_before_the_browser_closes(self):
        # Killing the browser is no way to leave: Zoom showed the bot's frozen tile for minutes.
        trace = []

        class Page:
            async def goto(self, url, **kwargs):
                trace.append(('goto', url))

        class Browser:
            def __init__(self, env): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): trace.append(('close',))
            async def get_page(self): return Page()

        class Adapter:
            platform_id = 'zoom'; capabilities = Capabilities()
            def __init__(self, url, page, stop, stage): pass
            async def join(self, *args): pass
            async def leave(self):
                trace.append(('leave',))
                raise RuntimeError('Zoom still showed the meeting after Leave and Leave Meeting')
        state = {}
        async with joined_meeting('https://zoom.us/j/123', 'Smitline AI', '', {}, asyncio.Event(),
                                  lambda _: None, state, browser_factory=Browser,
                                  adapter_factory=Adapter):
            pass
        self.assertEqual(trace, [('leave',), ('goto', 'about:blank'), ('close',)])
        self.assertEqual(state['leaveState'], 'leave_failed')
        self.assertIn('Zoom still showed the meeting', state['leaveError'])

    async def test_the_voice_having_left_the_meeting_is_not_left_again(self):
        from adapters_base import leave_meeting
        trace = []

        class Browser:
            def __init__(self, env): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): trace.append('close')
            async def get_page(self): return 'page'

        class Adapter:
            platform_id = 'zoom'; capabilities = Capabilities()
            def __init__(self, url, page, stop, stage): pass
            async def join(self, *args): pass
            async def leave(self): trace.append('leave')
        state = {}
        async with joined_meeting('https://zoom.us/j/123', 'Smitline AI', '', {}, asyncio.Event(),
                                  lambda _: None, state, browser_factory=Browser,
                                  adapter_factory=Adapter) as (_page, adapter):
            self.assertTrue(await leave_meeting(adapter, state))  # as bridge.run_voice does
        self.assertEqual(trace, ['leave', 'close'])
        self.assertEqual(state['leaveState'], 'left')

    async def test_guest_denied_without_google_profile_stays_required(self):
        class Browser:
            def __init__(self, env): self.env=env
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            async def get_page(self): return self.env
        class Adapter:
            platform_id='meet'; capabilities=Capabilities()
            signed_in_profile=('google-connected','google')
            def __init__(self, url,page,stop,stage): pass
            async def join(self, *args): raise AuthenticationRequired()
            async def leave(self): return None
        with tempfile.TemporaryDirectory() as directory:
            state={}
            with self.assertRaises(AuthenticationRequired):
                async with joined_meeting(
                    'https://meet.google.com/aaa-bbbb-ccc','Colleague','',{},asyncio.Event(),
                    lambda _: None, state, profile_root=Path(directory),
                    browser_factory=Browser, adapter_factory=Adapter,
                ):
                    pass
            self.assertEqual(state['authenticationState'], 'required')
