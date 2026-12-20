import asyncio
import unittest
from unittest import mock
from playwright.async_api import Error as PlaywrightError, async_playwright
import adapters
from adapters import create_adapter
from adapters_base import AuthenticationRequired, GuestRefused, UnmuteNotAllowed
from meeting_urls import platform_for_url, normalize_url

class UrlTests(unittest.TestCase):
    def test_supported_invites(self):
        self.assertEqual(platform_for_url('https://us05web.zoom.us/j/123?pwd=x'), 'zoom')
        for url in ('https://teams.microsoft.com/l/meetup-join/abc?context=x', 'https://teams.live.com/meet/123?p=x'):
            self.assertEqual(platform_for_url(url), 'teams')
        self.assertEqual(platform_for_url('https://meet.google.com/aaa-bbbb-ccc'), 'meet')
        self.assertEqual(platform_for_url('https://meet.google.com/abc-defg-hij?authuser=0'), 'meet')
        self.assertEqual(normalize_url('https://zoom.us/j/123?pwd=x'), 'https://zoom.us/wc/join/123?pwd=x')
        # The web client's own address, copied from the browser.
        for link in ('https://zoom.us/wc/123/join?pwd=x', 'https://zoom.us/wc/join/123?pwd=x',
                     'https://zoom.us/wc/123/start?pwd=x', 'https://zoom.us/wc/123?pwd=x'):
            self.assertEqual(normalize_url(link), 'https://zoom.us/wc/join/123?pwd=x')
        self.assertEqual(normalize_url('https://meet.google.com/aaa-bbbb-ccc'), 'https://meet.google.com/aaa-bbbb-ccc')
        for url in ('https://kaelor.daily.co/Tq9-room_2', 'https://kaelor-labs.daily.co/abc/',
                    'https://kaelor.daily.co/abc?t=token'):
            self.assertEqual(platform_for_url(url), 'daily')
        self.assertEqual(normalize_url('https://kaelor.daily.co/abc?t=x#y'), 'https://kaelor.daily.co/abc?t=x')
    def test_rejects_unsafe_and_unsupported(self):
        for url in (
            'http://zoom.us/j/123', 'https://zoom.us.evil.com/j/123',
            'https://notzoom.us/j/123', 'https://a.b.zoom.us/j/123', 'https://' + 'a-' * 32 + '.zoom.us/j/123',
            'https://teams.microsoft.com.evil.org/meet/123', 'https://teams.microsoft.us/meet/123',
            'https://user:password@zoom.us/j/123', 'https://zoom.us:8443/j/123',
            'https://meet.google.com/abc', 'https://zoom.us/j/123/evil',
            'http://meet.google.com/aaa-bbbb-ccc',
            'https://meet.google.com.evil.org/aaa-bbbb-ccc',
            'https://www.meet.google.com/aaa-bbbb-ccc',
            'https://user:pass@meet.google.com/aaa-bbbb-ccc',
            'https://meet.google.com:8443/aaa-bbbb-ccc',
            'https://meet.google.com/',
            'https://meet.google.com/landing',
            'https://meet.google.com/new',
            'https://meet.google.com/lookup/nickname',
            'https://meet.google.com/aaa-bbbb-ccc/event',
            'https://workspace.google.com/meet/aaa-bbbb-ccc',
            'https://stream.meet.google.com/aaa-bbbb-ccc',
            'http://kaelor.daily.co/abc', 'https://daily.co/abc', 'https://www.daily.co/pricing/',
            'https://kaelor.daily.co/', 'https://kaelor.daily.co/abc/def',
            'https://kaelor.daily.co.evil.org/abc', 'https://a.b.daily.co/abc',
            'https://user:pass@kaelor.daily.co/abc', 'https://kaelor.daily.co:8443/abc',
            'https://kaelor.daily.co/abc%2Fdef', 'https://-bad.daily.co/abc',
        ):
            with self.subTest(url=url), self.assertRaises(ValueError): platform_for_url(url)

# Headless Chromium sometimes crashes while starting on CI runners (SIGSEGV before the first
# page opens, in about one run of twenty). That has nothing to do with the code under test,
# so the fixture starts it again instead of failing the run.
LAUNCH_ATTEMPTS = 3

class BrowserCase(unittest.IsolatedAsyncioTestCase):
    """A real page (self.page) for each test; test_zoom_join.py uses it too."""
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        for attempt in range(LAUNCH_ATTEMPTS):
            browser = None
            try:
                browser = await self.pw.chromium.launch(headless=True, executable_path=self.pw.chromium.executable_path, args=['--no-sandbox'])
                page = await browser.new_page()
            except PlaywrightError:
                if browser is not None:
                    try:
                        await browser.close()
                    except PlaywrightError:
                        pass
                if attempt == LAUNCH_ATTEMPTS - 1:
                    await self.pw.stop()
                    raise
                continue
            self.browser, self.page = browser, page
            break
        self.stop = asyncio.Event()
        self.stages = []
    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()
    def adapter(self, teams=True, meet=False):
        if meet:
            url = 'https://meet.google.com/aaa-bbbb-ccc'
        elif teams:
            url = 'https://teams.microsoft.com/meet/123'
        else:
            url = 'https://zoom.us/j/123'
        return create_adapter(url, self.page, self.stop, self.stages.append)

class ToolbarInAWindow(BrowserCase):
    """Zoom's toolbar as in a real meeting: the browser's window is 720 high, the page in it is not,
    Playwright knows no size for it (viewport_size is None), and the toolbar slides below the page
    while the pointer rests. Pointing at 712 then moved nothing: Smitline joined and stayed muted for
    the whole meeting, and never saw who was there (2026-12-19)."""
    ZOOM_TOOLBAR = '''
      <style>body { margin: 0; height: 100vh; overflow: hidden }
        #toolbar { position: fixed; left: 0; right: 0; bottom: -52px; height: 48px; transition: bottom .2s }
        #toolbar.up { bottom: 0 }</style>
      <div id="toolbar">
        <button id="mic" aria-label="unmute my microphone">mic</button>
        <button id="cam" aria-label="start my video">cam</button>
        <button id="people" aria-label="open the participants list pane,[2] particpants">people</button>
        <button id="leave" aria-label="Leave">leave</button>
      </div><div id="list"></div>
      <script>
        window.shortcuts = 0;
        let rest = null;
        const toolbar = document.querySelector('#toolbar'), swap = (id, one, other) => {
          const button = document.querySelector(id);
          button.onclick = () => button.setAttribute('aria-label', button.getAttribute('aria-label') === one ? other : one);
        };
        document.addEventListener('mousemove', () => {
          toolbar.className = 'up'; clearTimeout(rest); rest = setTimeout(() => { toolbar.className = ''; }, 600);
        });
        document.addEventListener('keydown', () => { window.shortcuts += 1; });
        swap('#mic', 'unmute my microphone', 'mute my microphone');
        swap('#cam', 'start my video', 'stop my video');
        document.querySelector('#people').onclick = () => {
          document.querySelector('#list').innerHTML = '<span class="participants-item__display-name">Smith Lee</span>';
        };
      </script>'''

    async def asyncSetUp(self):
        await super().asyncSetUp()
        context = await self.browser.new_context(no_viewport=True)
        self.page = await context.new_page()
        session = await context.new_cdp_session(self.page)
        window = await session.send('Browser.getWindowForTarget')
        await session.send('Browser.setWindowBounds', {'windowId': window['windowId'],
                                                       'bounds': {'width': 1279, 'height': 632}})
        await self.page.set_content(self.ZOOM_TOOLBAR)
        for _ in range(50):
            if await self.page.evaluate('innerHeight') <= 632:
                break
            await asyncio.sleep(.05)

    async def test_zoom_controls_work_after_its_toolbar_has_slid_away(self):
        self.assertIsNone(self.page.viewport_size)
        height = await self.page.evaluate('innerHeight')
        self.assertLessEqual(height, 632)
        out_of_reach = await self.page.locator('#mic').evaluate('button => button.getBoundingClientRect().y')
        self.assertGreater(out_of_reach, height)
        a = self.adapter(False)
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')
        await asyncio.sleep(1)  # it slides away again
        await a.enable_camera()
        self.assertEqual(await a.get_camera_state(), 'on')
        await asyncio.sleep(1)
        self.assertEqual(await a.get_participant_names(), ['Smith Lee'])
        self.assertEqual(await self.page.evaluate('window.shortcuts'), 0)  # its buttons, not the shortcuts

class BrowserFixtures(BrowserCase):
    async def test_teams_lobby_is_not_admission(self):
        await self.page.route('**/*', lambda route: route.fulfill(body='<p>Please wait, someone will let you in</p><button>Leave</button><button>Unmute</button>', content_type='text/html'))
        a = self.adapter()
        task = asyncio.create_task(a.join('https://teams.microsoft.com/meet/123', 'Colleague'))
        try:
            for _ in range(30):
                if 'waiting_for_admission' in self.stages: break
                await asyncio.sleep(.05)
            self.assertFalse(task.done())
            await self.page.locator('p').evaluate('(p) => p.remove()')
            await asyncio.wait_for(task, 2)
            self.assertIn('admitted', self.stages)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async def test_teams_auth_failure(self):
        await self.page.route('**/*', lambda route: route.fulfill(body='Sign in to join this meeting'))
        with self.assertRaises(AuthenticationRequired) as signin:
            await self.adapter().join('https://teams.microsoft.com/meet/123', 'Colleague')
        self.assertEqual(signin.exception.kind, 'sign_in_required')
        # An organizer who keeps anonymous people out: restricted, still an AuthenticationRequired.
        await self.page.unroute('**/*')
        await self.page.route('**/*', lambda route: route.fulfill(
            body="Anonymous users can't join this meeting"))
        with self.assertRaises(AuthenticationRequired) as restricted:
            await self.adapter().join('https://teams.microsoft.com/meet/123', 'Colleague')
        self.assertEqual(restricted.exception.kind, 'restricted')
    async def test_mute_controls_and_chat_capabilities(self):
        await self.page.set_content('''<button onclick="this.innerText=this.innerText==='Unmute'?'Mute':'Unmute'">Unmute</button><button>Mute all</button>''')
        a = self.adapter()
        self.assertEqual(await a.get_microphone_state(), 'muted')
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')
        await a.mute()
        self.assertEqual(await a.get_microphone_state(), 'muted')
        self.assertFalse(await a.chat_available())
        await self.page.set_content('<p>You were removed from the meeting</p>')
        self.assertTrue(await a.has_ended())
    async def test_zoom_reads_its_participants_panel(self):
        # Zoom's web client markup as Recall.ai's Zoom bot guide reads it (June 2026): the toolbar
        # button opens the panel, which lists display names; labels such as (Host, me) are apart.
        await self.page.set_content('''
            <button aria-label="open the participants list pane,[3] particpants" onclick="
                document.getElementById('panel').innerHTML =
                  '<div class=participants-item__item-layout><span class=participants-item__display-name>Smitline AI</span><span class=participants-item__name-label>(me)</span></div>' +
                  '<div class=participants-item__item-layout><span class=participants-item__display-name>Smith Lee</span><span class=participants-item__name-label>(Host)</span></div>' +
                  '<div class=participants-item__item-layout><span class=participants-item__display-name>Priya  Shah</span></div>'">Participants</button>
            <div id="panel"></div>''')
        a = self.adapter(False)
        # The count comes from the button's label, without opening the panel.
        self.assertEqual(await a.get_participant_count(), 3)
        self.assertEqual(await a.get_participant_names(), ['Smitline AI', 'Smith Lee', 'Priya Shah'])
        # Open already: read without clicking again (a second click would close it).
        self.assertEqual(await a.get_participant_names(), ['Smitline AI', 'Smith Lee', 'Priya Shah'])
        await self.page.set_content('<p>No participants button here</p>')
        self.assertEqual(await a.get_participant_names(), [])
        self.assertIsNone(await a.get_participant_count())

    async def test_zoom_counts_everyone_while_its_panel_is_open(self):
        # 2026-12-19: the open panel's button closes it and has no count, and the list draws only the
        # people in view; the heading counts them all. The button's first press did nothing.
        await self.page.set_content('''
            <button id="people" aria-label="open the participants list pane,[25] particpants">25 Participants</button>
            <div id="panel"></div>
            <script>
              window.presses = 0;
              const people = document.querySelector('#people');
              people.onclick = () => {
                window.presses += 1;
                if (window.presses === 1) return;
                people.setAttribute('aria-label', 'close the participants list pane');
                document.querySelector('#panel').innerHTML =
                  '<div class="panel-shell participants-section-container"><h2>Participants (25)</h2>' +
                  '<div class="participants-item__item-layout"><span class="participants-item__display-name">Smitline AI</span><span class="participants-item__name-label">(Me)</span></div>' +
                  '<div class="participants-item__item-layout"><span class="participants-item__display-name">Room (4)</span><span class="participants-item__name-label">(Host)</span></div></div>';
              };
            </script>''')
        a = self.adapter(False)
        self.assertEqual(await a.get_participant_count(), 25)
        self.assertEqual(await a.get_participant_names(), ['Smitline AI', 'Room (4)'])
        self.assertEqual(await self.page.evaluate('window.presses'), 2)
        self.assertEqual(await a.get_participant_count(), 25)
        # Without a heading it knows, the names it lists.
        await self.page.evaluate("document.querySelector('h2').remove()")
        self.assertEqual(await a.get_participant_count(), 2)

    async def test_a_failed_zoom_chat_post_says_what_zoom_showed(self):
        await self.page.set_content('''
            <button aria-label="open the chat pane">Chat</button>
            <button aria-label="Send chat to Everyone">To: Everyone</button>
            <div contenteditable="true" role="textbox" aria-label="Type message here"></div>''')
        a = self.adapter(False)
        with self.assertRaises(RuntimeError) as caught:
            await a.send_chat_message('From the agent:\nhttps://example.com/pr/75')
        self.assertIn('chat controls seen', str(caught.exception))
        self.assertIn('open the chat pane', str(caught.exception))
        self.assertIn('Send chat to Everyone', str(caught.exception))

    async def test_zoom_chat_posts_one_line(self):
        await self.page.set_content('''
            <button aria-label="close the chat panel">Chat</button>
            <button aria-label="Send chat to Everyone please select a receiver">Everyone</button>
            <div contenteditable="true" role="textbox" id="box"
                 onkeydown="if (event.key === 'Enter') { window.sent = this.innerText; this.innerText = ''; }"></div>''')
        a = self.adapter(False)
        await a.send_chat_message("From Smith's agent, request r1 for Priya:\nhttps://example.com/pr/75")
        self.assertEqual(await self.page.evaluate('window.sent'),
                         "From Smith's agent, request r1 for Priya: | https://example.com/pr/75")

    async def test_zoom_controls_and_end(self):
        await self.page.set_content('''<button aria-label="Unmute my microphone" onclick="this.setAttribute('aria-label',this.getAttribute('aria-label').startsWith('Unmute')?'Mute my microphone':'Unmute my microphone')">mic</button>''')
        a = self.adapter(False)
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')
        await a.mute()
        self.assertEqual(await a.get_microphone_state(), 'muted')
        await self.page.set_content('<p>The meeting has been ended</p>')
        self.assertTrue(await a.has_ended())

    async def test_zoom_and_teams_camera_controls(self):
        await self.page.set_content(
            '''<button aria-label="Start video" onclick="this.setAttribute('aria-label',this.getAttribute('aria-label').startsWith('Start')?'Stop video':'Start video')">cam</button>'''
        )
        zoom = self.adapter(False)
        self.assertTrue(zoom.capabilities.camera)
        self.assertEqual(await zoom.get_camera_state(), 'off')
        await zoom.enable_camera()
        self.assertEqual(await zoom.get_camera_state(), 'on')
        await zoom.disable_camera()
        self.assertEqual(await zoom.get_camera_state(), 'off')
        await self.page.set_content(
            '''<button aria-label="Turn camera on" onclick="this.setAttribute('aria-label',this.getAttribute('aria-label').includes('on')?'Turn camera off':'Turn camera on')">cam</button>'''
        )
        teams = self.adapter()
        self.assertTrue(teams.capabilities.camera)
        self.assertEqual(await teams.get_camera_state(), 'off')
        await teams.enable_camera()
        self.assertEqual(await teams.get_camera_state(), 'on')

    async def test_blocked_camera_is_reported_without_join(self):
        await self.page.set_content('<button aria-label="Turn camera on" disabled>cam</button>')
        teams = self.adapter()
        self.assertEqual(await teams.get_camera_state(), 'blocked')

    async def test_zoom_reveals_hidden_toolbar_before_remuting(self):
        await self.page.set_content('''
          <style>#mic { display: none }</style>
          <button id="mic" aria-label="Mute my microphone"
            onclick="this.setAttribute('aria-label','Unmute my microphone')">mic</button>
          <script>
            document.addEventListener('mousemove', () => {
              document.querySelector('#mic').style.display = 'block';
            });
          </script>
        ''')
        a = self.adapter(False)
        self.assertEqual(await a.get_microphone_state(), 'open')
        await a.mute()
        self.assertEqual(await a.get_microphone_state(), 'muted')

    async def test_zoom_tries_its_shortcut_only_when_a_press_did_nothing(self):
        # A machine that is busy joining shows the microphone open a second after the click: the
        # shortcut, pressed sooner, closed it again and nobody heard Smitline.
        await self.page.set_content('''
          <button aria-label="unmute my microphone">mic</button>
          <script>
            window.shortcuts = 0;
            const mic = document.querySelector('button');
            const turn = () => setTimeout(() => mic.setAttribute('aria-label',
              mic.getAttribute('aria-label').startsWith('unmute') ? 'mute my microphone' : 'unmute my microphone'), 1000);
            mic.onclick = turn;
            document.addEventListener('keydown', event => {
              if (event.altKey && event.key.toLowerCase() === 'a') { window.shortcuts += 1; turn(); }
            });
          </script>
        ''')
        a = self.adapter(False)
        await a.unmute()
        await asyncio.sleep(1.2)
        self.assertEqual(await a.get_microphone_state(), 'open')
        self.assertEqual(await self.page.evaluate('window.shortcuts'), 0)

    async def test_zoom_says_so_when_the_microphone_stays_shut(self):
        await self.page.set_content('<button aria-label="unmute my microphone">mic</button>')
        with mock.patch.object(adapters, 'ZOOM_MICROPHONE_SECONDS', 0.5), \
                mock.patch.object(adapters, 'ZOOM_MICROPHONE_FOLLOWS_SECONDS', 0.3), \
                self.assertRaisesRegex(RuntimeError, 'Zoom microphone could not be confirmed open'):
            await self.adapter(False).unmute()

    async def test_zoom_leaves_an_unmute_alone_that_the_host_switched_off(self):
        await self.page.set_content('''
          <button aria-label="unmute my microphone" disabled>mic</button>
          <script>window.keys = 0; document.addEventListener('keydown', () => { window.keys += 1; });</script>''')
        a = self.adapter(False)
        with mock.patch.object(adapters, 'ZOOM_MICROPHONE_SECONDS', 1.0), \
                mock.patch.object(adapters, 'ZOOM_MICROPHONE_FOLLOWS_SECONDS', 0.1), \
                self.assertRaisesRegex(RuntimeError, 'could not be confirmed open'):
            await a.unmute()
        self.assertEqual(await self.page.evaluate('window.keys'), 0)
        # Once it can be pressed, it is.
        await self.page.evaluate('''() => { const mic = document.querySelector('button'); mic.disabled = false;
          mic.onclick = () => mic.setAttribute('aria-label', 'mute my microphone'); }''')
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')

    async def test_zoom_stops_when_the_host_lets_nobody_unmute(self):
        await self.page.set_content('''
          <button aria-label="unmute my microphone">mic</button><p></p>
          <script>
            window.presses = 0;
            document.querySelector('button').onclick = () => { window.presses += 1;
              document.querySelector('p').textContent = 'The host is not allowing participants to unmute themselves'; };
          </script>''')
        with mock.patch.object(adapters, 'ZOOM_MICROPHONE_FOLLOWS_SECONDS', 0.2), self.assertRaises(UnmuteNotAllowed):
            await self.adapter(False).unmute()
        self.assertEqual(await self.page.evaluate('window.presses'), 1)

    async def test_a_control_that_changes_while_it_is_read_is_not_waited_for(self):
        # Zoom's camera button turned from Start Video to Stop Video between two questions, and the
        # second waited 30 seconds for the first label (2026-12-19).
        await self.page.set_content('''
          <button id="mic">x</button><button id="cam">x</button><button id="teams">x</button>
          <script>
            const labels = {mic: ['mute my microphone', 'unmute my microphone'],
                            cam: ['start my video', 'stop my video'],
                            teams: ['Turn camera on', 'Turn camera off']};
            let turn = 0;
            const flip = () => { turn = 1 - turn; for (const id in labels)
              document.getElementById(id).setAttribute('aria-label', labels[id][turn]); };
            flip(); setInterval(flip, 3);
          </script>
        ''')
        zoom, teams = self.adapter(False), self.adapter()
        began = asyncio.get_running_loop().time()
        for _ in range(60):
            self.assertIn(await zoom.get_microphone_state(), ('open', 'muted'))
            self.assertIn(await zoom.get_camera_state(), ('on', 'off'))
        self.assertLess(asyncio.get_running_loop().time() - began, 5)
        # Teams' takes a few questions still, each with its limit.
        await asyncio.wait_for(teams.get_camera_state(), 5)

    async def test_zoom_reads_its_microphone_from_the_right_button(self):
        hidden, shown = '<button hidden aria-label="{}">mic</button>', '<button aria-label="{}">mic</button>'
        for expected, buttons in (
                # Its toolbar hidden: the labels still say it.
                ('open', hidden.format('Mute my microphone (Alt+A)')),
                ('muted', hidden.format('Unmute my microphone (Alt+A)')),
                # The host's controls for everyone are not Smitline's own.
                ('unknown', shown.format('Mute All') + shown.format('Unmute All')),
                # A stale hidden copy does not overrule the button that shows, in either order.
                ('muted', hidden.format('Mute my microphone') + shown.format('Unmute my microphone')),
                ('open', shown.format('Mute my microphone') + hidden.format('Unmute my microphone'))):
            with self.subTest(buttons):
                await self.page.set_content(buttons)
                self.assertEqual(await self.adapter(False).get_microphone_state(), expected)

    async def test_zoom_presses_the_other_way_when_the_pointer_does_nothing(self):
        # In a real meeting Alt+A did nothing either (2026-12-19): its own click() comes before it.
        await self.page.set_content('''
          <button aria-label="unmute my microphone">mic</button>
          <script>
            window.ways = [];
            document.querySelector('button').onclick = event => {
              window.ways.push(event.isTrusted ? 'pointer' : 'by itself');
              if (!event.isTrusted) event.target.setAttribute('aria-label', 'mute my microphone');
            };
            document.addEventListener('keydown', () => window.ways.push('key'));
          </script>''')
        a = self.adapter(False)
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')
        self.assertEqual(await self.page.evaluate('window.ways'), ['pointer', 'by itself'])

    async def test_zoom_without_a_microphone_control_presses_nothing(self):
        # After a leave that failed, its page is unloaded: muting it took six seconds of shortcuts.
        await self.page.set_content('''
          <p>Nothing here</p>
          <script>window.keys = 0; document.addEventListener('keydown', () => { window.keys += 1; });</script>''')
        loop = asyncio.get_running_loop()
        began = loop.time()
        with self.assertRaisesRegex(RuntimeError, 'Zoom shows no microphone control'):
            await self.adapter(False).mute()
        self.assertLess(loop.time() - began, 2.5)
        self.assertEqual(await self.page.evaluate('window.keys'), 0)

    async def test_zoom_waits_for_a_microphone_control_that_comes_a_moment_later(self):
        await self.page.set_content('''
          <div id="toolbar"></div>
          <script>
            setTimeout(() => {
              document.querySelector('#toolbar').innerHTML = '<button aria-label="unmute my microphone">mic</button>';
              document.querySelector('button').onclick = event => event.target.setAttribute('aria-label', 'mute my microphone');
            }, 2000);
          </script>''')
        a = self.adapter(False)
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')

    async def test_zoom_ignores_stale_hidden_microphone_control(self):
        await self.page.set_content('''
          <button hidden aria-label="Unmute my microphone">stale</button>
          <button id="mic" aria-label="Mute my microphone"
            onclick="this.setAttribute('aria-label','Unmute my microphone')">mic</button>
        ''')
        a = self.adapter(False)
        self.assertEqual(await a.get_microphone_state(), 'open')
        await a.mute()
        self.assertEqual(await a.get_microphone_state(), 'muted')

    async def test_zoom_uses_shortcut_when_visible_click_does_not_change_state(self):
        await self.page.set_content('''
          <button aria-label="Unmute my microphone">mic</button>
          <script>
            document.addEventListener('keydown', event => {
              if (event.altKey && event.key.toLowerCase() === 'a') {
                document.querySelector('button').setAttribute('aria-label','Mute my microphone');
              }
            });
          </script>
        ''')
        a = self.adapter(False)
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')

    async def test_teams_participant_count_is_explicit(self):
        a = self.adapter()
        for label in ('People (1)', 'Participants 1', 'Show participants (1)'):
            await self.page.set_content(f'<button aria-label="{label}">People</button>')
            self.assertEqual(await a.get_participant_count(), 1)
        await self.page.set_content('<button>People (2)</button><p>Participants 1</p>')
        self.assertEqual(await a.get_participant_count(), 2)
        for html in ('<button>People</button>', '<p>People (1)</p>', '<button hidden>People (1)</button>', '<button>People (0)</button>'):
            await self.page.set_content(html)
            self.assertIsNone(await a.get_participant_count())

    async def test_meet_lobby_is_not_admission(self):
        await self.page.route('**/*', lambda route: route.fulfill(
            body='<p>Asking to be let in</p><button>Leave call</button><button>Turn on mic</button>',
            content_type='text/html'))
        a = self.adapter(meet=True)
        task = asyncio.create_task(a.join('https://meet.google.com/aaa-bbbb-ccc', 'Colleague'))
        try:
            for _ in range(30):
                if 'waiting_for_admission' in self.stages: break
                await asyncio.sleep(.05)
            self.assertFalse(task.done())
            await self.page.locator('p').evaluate('(p) => p.remove()')
            await asyncio.wait_for(task, 2)
            self.assertIn('admitted', self.stages)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_meet_guest_prejoin_then_admission(self):
        html = (
            '<input placeholder="Your name">'
            '<button>Ask to join</button>'
            '<button>Turn off mic</button>'
            '<button>Turn off camera</button>'
        )
        await self.page.route('**/*', lambda route: route.fulfill(body=html, content_type='text/html'))
        a = self.adapter(meet=True)
        task = asyncio.create_task(a.join('https://meet.google.com/aaa-bbbb-ccc', 'Colleague'))
        try:
            for _ in range(40):
                if 'joining' in self.stages: break
                await asyncio.sleep(.05)
            self.assertIn('joining', self.stages)
            self.assertFalse(task.done())
            await self.page.evaluate("""() => {
              document.body.innerHTML = '<button>Leave call</button><button>Turn on mic</button><button>Turn off camera</button>';
            }""")
            await asyncio.wait_for(task, 2)
            self.assertIn('admitted', self.stages)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_meet_takes_the_guest_door_beside_the_sign_in(self):
        # 2026-12-19: "sign in to join" was read as a refusal with "Continue as guest" right above it.
        await self.page.route('**/*', lambda route: route.fulfill(content_type='text/html', body='''
            <button id="guest">Continue as guest arrow_forward</button><p>Or sign in to join</p>
            <button>Sign in with Google</button><script>
              document.querySelector('#guest').onclick = () => {
                document.body.innerHTML = '<input placeholder="Your name"><button id="ask">Ask to join</button>'
                  + '<p>Or sign in to join</p>';
                document.querySelector('#ask').onclick = () => {
                  window.asked = document.querySelector('input').value;
                  document.body.innerHTML = '<p>Asking to be let in</p><button>Leave call</button><button>Turn on mic</button>';
                };
              };</script>'''))
        task = asyncio.create_task(self.adapter(meet=True).join('https://meet.google.com/aaa-bbbb-ccc', 'Smitline AI'))
        try:
            for _ in range(80):
                if 'waiting_for_admission' in self.stages or task.done(): break
                await asyncio.sleep(.05)
            self.assertIn('waiting_for_admission', self.stages)
            self.assertEqual(await self.page.evaluate('asked'), 'Smitline AI')
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_meet_auth_failure_and_guest_denial(self):
        await self.page.route('**/*', lambda route: route.fulfill(body='Sign in to join this video call'))
        with self.assertRaises(AuthenticationRequired) as signin:
            await self.adapter(meet=True).join('https://meet.google.com/aaa-bbbb-ccc', 'Colleague')
        self.assertNotIsInstance(signin.exception, GuestRefused)
        self.assertEqual(signin.exception.kind, 'sign_in_required')
        await self.page.unroute('**/*')
        await self.page.route('**/*', lambda route: route.fulfill(
            body='Only people invited by the host can join this call'))
        with self.assertRaises(AuthenticationRequired) as restricted:
            await self.adapter(meet=True).join('https://meet.google.com/aaa-bbbb-ccc', 'Colleague')
        self.assertEqual(restricted.exception.kind, 'restricted')
        await self.page.unroute('**/*')
        await self.page.route('**/*', lambda route: route.fulfill(
            body="You can't join this video call"))
        # Google's refusal of the guest is its own error, and still an AuthenticationRequired so the
        # join retries with a connected Google account.
        with self.assertRaises(GuestRefused) as refused:
            await self.adapter(meet=True).join('https://meet.google.com/aaa-bbbb-ccc', 'Colleague')
        self.assertIsInstance(refused.exception, AuthenticationRequired)
        self.assertIn('turned away', str(refused.exception))
        self.assertEqual(refused.exception.kind, 'guest_refused')

    async def test_meet_mute_camera_chat_end_and_degraded_policy(self):
        await self.page.set_content('''
          <button onclick="this.innerText=this.innerText==='Turn on mic'?'Turn off mic':'Turn on mic'">Turn on mic</button>
          <button onclick="this.setAttribute('aria-label', this.getAttribute('aria-label')==='Turn on camera'?'Turn off camera':'Turn on camera')" aria-label="Turn on camera">cam</button>
        ''')
        a = self.adapter(meet=True)
        self.assertTrue(a.capabilities.camera)
        self.assertEqual(await a.get_microphone_state(), 'muted')
        await a.unmute()
        self.assertEqual(await a.get_microphone_state(), 'open')
        await a.mute()
        self.assertEqual(await a.get_microphone_state(), 'muted')
        await a.connect_audio()
        self.assertEqual(await a.get_microphone_state(), 'muted')
        self.assertEqual(await a.get_camera_state(), 'off')
        await a.enable_camera()
        self.assertEqual(await a.get_camera_state(), 'on')
        await a.disable_camera()
        self.assertEqual(await a.get_camera_state(), 'off')
        self.assertFalse(await a.chat_available())
        with self.assertRaises(RuntimeError):
            await a.send_chat_message('hello')
        await self.page.set_content('<button aria-label="Turn on camera" disabled>cam</button>')
        self.assertEqual(await a.get_camera_state(), 'blocked')
        await self.page.set_content('<p>You\'ve been removed from the meeting</p>')
        self.assertTrue(await a.has_ended())
        await self.page.set_content('<p>You left the meeting</p>')
        self.assertTrue(await a.has_ended())

    async def test_meet_participant_count_and_cleanup_leave(self):
        a = self.adapter(meet=True)
        await self.page.set_content('<button aria-label="People (2)">People</button>')
        self.assertEqual(await a.get_participant_count(), 2)
        await self.page.set_content('<button>People</button>')
        self.assertIsNone(await a.get_participant_count())
        await self.page.set_content('<button id="leave">Leave call</button><button>Turn off mic</button>')
        await self.page.locator('#leave').evaluate('''(el) => el.addEventListener("click", () => {
            window.left = true;
            document.body.innerHTML = "<p>You left the meeting</p><button>Rejoin</button>";
        })''')
        await a.leave()
        self.assertTrue(await self.page.evaluate('window.left'))

    # Leaving -------------------------------------------------------------------------------

    # Zoom's web client as the 2026-11-05 test met it: the toolbar hides after a moment without
    # pointer movement, and Leave opens a confirmation (a host's also offers End Meeting for All).
    ZOOM_MEETING = '''
      <style>#toolbar, #confirm { display: none }</style>
      <div id="video">Smith Lee</div>
      <footer id="toolbar">
        <button aria-label="Mute my microphone">mic</button>
        <button id="leave" aria-label="Leave">Leave</button>
      </footer>
      <div id="confirm" class="leave-meeting-options">
        <button id="end-all">End Meeting for All</button>
        <button id="leave-meeting">Leave Meeting</button>
      </div>
      <script>
        window.clicks = [];
        let hide = null;
        const toolbar = document.querySelector('#toolbar');
        document.addEventListener('mousemove', () => {
          toolbar.style.display = 'block';
          clearTimeout(hide);
          hide = setTimeout(() => { toolbar.style.display = 'none'; }, 1500);
        });
        document.querySelector('#leave').addEventListener('click', () => {
          window.clicks.push('leave');
          setTimeout(() => { document.querySelector('#confirm').style.display = 'block'; }, 150);
        });
        document.querySelector('#end-all').addEventListener('click', () => window.clicks.push('end-all'));
        document.querySelector('#leave-meeting').addEventListener('click', () => {
          window.clicks.push('leave-meeting');
          if (window.leaveWorks !== false) {
            setTimeout(() => { document.body.innerHTML = '<p>You have left the meeting.</p>'; }, 200);
          }
        });
      </script>'''

    async def test_zoom_leaves_through_its_hidden_toolbar_and_the_confirmation(self):
        # 2026-11-05: Leave was clicked only if visible and Leave Meeting never, so the bot stayed
        # until its browser was killed and Zoom showed its frozen tile for four minutes.
        await self.page.set_content(self.ZOOM_MEETING)
        a = self.adapter(False)
        self.assertFalse(await self.page.locator('#leave').is_visible())  # the toolbar is hidden
        loop = asyncio.get_running_loop()
        began = loop.time()
        await a.leave()
        self.assertLess(loop.time() - began, 2.5)  # at the first try, not after a second
        self.assertEqual(await self.page.evaluate('window.clicks'), ['leave', 'leave-meeting'])
        self.assertIn('You have left the meeting', await self.page.locator('body').inner_text())
        # Out already: a second leave clicks nothing.
        await self.page.evaluate('window.clicks = []')
        await a.leave()
        self.assertEqual(await self.page.evaluate('window.clicks'), [])

    async def test_zoom_answers_a_confirmation_that_is_already_open(self):
        await self.page.set_content(self.ZOOM_MEETING)
        await self.page.evaluate("document.querySelector('#confirm').style.display = 'block'")
        await self.adapter(False).leave()
        self.assertEqual(await self.page.evaluate('window.clicks'), ['leave-meeting'])

    # Zoom's web client on 2026-12-19, as a real meeting showed it: the question's answers are the items
    # of a menu, and they take the toolbar's place. In Smitline's browser a first press did nothing.
    ZOOM_MEETING_WITH_A_MENU = '''
      <footer><div class="footer__leave-btn-container">
        <button aria-label="mute my microphone">mic</button>
        <button class="footer-button-base__button" aria-label="Leave">Leave</button></div></footer>
      <div id="question"></div>
      <script>{  // a block, as the page is loaded twice in one test
        window.clicks = []; window.dead = new Set(['leave', 'leave-meeting']);
        const press = (name, then) => () => {
          window.clicks.push(name);
          if (window.dead.delete(name)) return;
          then();
        };
        const question = document.querySelector('#question');
        document.querySelector('[aria-label=Leave]').onclick = press('leave', () => {
          question.innerHTML = `<div class="footer__inner leave-option-container">
            <div class="leave-meeting-options leave-meeting-options-position" role="menu"><div class="leave-meeting-options__inner">
              <button role="menuitem" class="zmu-btn leave-meeting-options__btn">End Meeting for All</button>
              <button role="menuitem" class="zmu-btn leave-meeting-options__btn">Leave Meeting</button></div></div>
            <div class="leave-option-container__btns"><div role="checkbox">Give feedback</div>
              <button class="leave-option-container__cancel-btn" aria-label="Cancel">Cancel</button></div></div>`;
          const [everyone, me] = question.querySelectorAll('[role=menuitem]');
          everyone.onclick = press('end-all', () => {});
          me.onclick = press('leave-meeting', () => { document.body.innerHTML = '<p>Home</p>'; });
        });
      }</script>'''

    async def test_zoom_leaves_through_a_menu_and_presses_again_when_nothing_happened(self):
        # 2026-12-19: Leave Meeting was looked for as a button only, so Smitline never pressed it, its
        # browser was stopped instead, and its frozen tile stayed in the meeting for minutes.
        await self.page.set_content(self.ZOOM_MEETING_WITH_A_MENU)
        loop = asyncio.get_running_loop()
        began = loop.time()
        with mock.patch.object(adapters, 'LEAVE_OUT_SECONDS', 1.0):
            await self.adapter(False).leave()
        self.assertEqual(await self.page.evaluate('window.clicks'),
                         ['leave', 'leave', 'leave-meeting', 'leave-meeting'])
        self.assertLess(loop.time() - began, 5)
        # With presses that work, at once, and each only once.
        await self.page.set_content(self.ZOOM_MEETING_WITH_A_MENU)
        await self.page.evaluate('window.dead.clear()')
        began = loop.time()
        await self.adapter(False).leave()
        self.assertEqual(await self.page.evaluate('window.clicks'), ['leave', 'leave-meeting'])
        self.assertLess(loop.time() - began, 1.5)

    async def test_zoom_says_so_when_it_cannot_leave(self):
        await self.page.set_content(self.ZOOM_MEETING)
        await self.page.evaluate('window.leaveWorks = false')
        with mock.patch.object(adapters, 'ZOOM_LEAVE_ASKS_SECONDS', 0.5), \
                mock.patch.object(adapters, 'LEAVE_OUT_SECONDS', 0.5), \
                self.assertRaisesRegex(RuntimeError, 'Zoom still showed the meeting'):
            await self.adapter(False).leave()
        self.assertNotIn('end-all', await self.page.evaluate('window.clicks'))

    async def test_zoom_has_left_once_the_meeting_is_over(self):
        a = self.adapter(False)
        for page in ('<p>This meeting has been ended by host</p>', '<p>You have left the meeting</p>'):
            await self.page.set_content(page)
            await a.leave()  # nothing to click, nothing raised

    async def test_teams_leaves_with_one_of_several_leave_controls(self):
        # Teams draws "Leave" with its shortcut, and an organizer's "Leave options" beside it:
        # a locator for any "leave" matched both and gave up (Playwright's strict mode).
        await self.page.set_content('''
          <button aria-label="Unmute">mic</button>
          <button id="options" aria-label="Leave options">v</button>
          <button id="leave" aria-label="Leave (Ctrl+Shift+H)">Leave</button>
          <script>
            window.clicks = [];
            document.querySelector('#options').addEventListener('click', () => window.clicks.push('options'));
            document.querySelector('#leave').addEventListener('click', () => {
              window.clicks.push('leave');
              document.body.innerHTML = '<p>You left the meeting</p><button>Rejoin</button>';
            });
          </script>''')
        await self.adapter().leave()
        self.assertEqual(await self.page.evaluate('window.clicks'), ['leave'])

    async def test_teams_says_so_when_it_cannot_leave(self):
        await self.page.set_content('<button aria-label="Leave">Leave</button><button>Unmute</button>')
        with mock.patch.object(adapters, 'LEAVE_OUT_SECONDS', 0.3), \
                self.assertRaisesRegex(RuntimeError, 'Teams still showed the meeting'):
            await self.adapter().leave()

    MEET_HOST_LEAVING = '''
      <button id="leave" aria-label="Leave call">call_end</button>
      <button aria-label="Turn off mic">mic</button>
      <div role="dialog" id="host" style="display: none">
        <button id="end" data-mdc-dialog-action="end">End the call for everyone</button>
        <button id="just">Just leave the call</button>
      </div>
      <script>
        window.clicks = [];
        document.querySelector('#leave').addEventListener('click', () => {
          window.clicks.push('leave');
          document.querySelector('#host').style.display = 'block';
        });
        document.querySelector('#end').addEventListener('click', () => window.clicks.push('end'));
        document.querySelector('#just').addEventListener('click', () => {
          window.clicks.push('just-leave');
          document.body.innerHTML = '<p>You left the meeting</p><button>Rejoin</button>';
        });
      </script>'''

    async def test_meet_host_only_leaves_and_never_ends_the_call_for_everyone(self):
        await self.page.set_content(self.MEET_HOST_LEAVING)
        await self.adapter(meet=True).leave()
        self.assertEqual(await self.page.evaluate('window.clicks'), ['leave', 'just-leave'])
        # The question already open: answered, and still never "End the call for everyone".
        await self.page.set_content(self.MEET_HOST_LEAVING)
        await self.page.evaluate("document.querySelector('#host').style.display = 'block'")
        await self.adapter(meet=True).leave()
        self.assertEqual(await self.page.evaluate('window.clicks'), ['just-leave'])


class RefusalKindTests(unittest.TestCase):
    """How a platform kept the browser out, as one of a few known words (adapters_base.JOIN_REFUSALS)."""

    def test_a_refusal_kind_is_one_of_the_known_words(self):
        from adapters_base import JoinRefused, join_refusal
        self.assertEqual(join_refusal(AuthenticationRequired()), 'sign_in_required')
        self.assertEqual(join_refusal(AuthenticationRequired('x', kind='restricted')), 'restricted')
        self.assertEqual(join_refusal(AuthenticationRequired('x', kind='made up')), 'sign_in_required')
        self.assertEqual(join_refusal(GuestRefused('x')), 'guest_refused')
        self.assertIsNone(join_refusal(RuntimeError('Zoom meeting ended or is invalid')))
        self.assertEqual(join_refusal(JoinRefused('x', kind='passcode_needed')), 'passcode_needed')
        self.assertEqual(join_refusal(JoinRefused('x', kind='made up')), 'guest_refused')

    def test_every_refusal_has_words_for_the_result(self):
        from adapters_base import JOIN_REFUSALS
        from call_result import REFUSED_JOIN_STEPS, REFUSED_JOINS, refused_join
        self.assertEqual(set(JOIN_REFUSALS), set(REFUSED_JOINS))
        self.assertLessEqual(set(REFUSED_JOIN_STEPS), set(REFUSED_JOINS))
        for kind in JOIN_REFUSALS:
            said = refused_join('zoom', kind)
            self.assertNotIn('{', said['reason'] + said['hint'])
            self.assertTrue(said['hint'].endswith('.'), kind)
