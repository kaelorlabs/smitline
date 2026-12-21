"""Joining Zoom from its web page: the pages a guest goes through, as Zoom showed them on 2026-12-19."""
import asyncio
import unittest
from unittest import mock

import test_adapters
import zoom_join
from adapters_base import AuthenticationRequired, JoinRefused
from zoom_join import JoinFormMissing, join_zoom, page_state

LINK = 'https://us05web.zoom.us/j/81234567899?pwd=aBcDeFgHiJkLmNoPqRsTuVwXyZ0123.1'
BARE_LINK = 'https://us05web.zoom.us/j/81234567899'
FOOTER = '© 2026 Zoom Communications, Inc. All rights reserved. Privacy & Legal Policies|Send Report'
FORM = ('Mute Start Video Enter Meeting Info Your Name Remember my name for future meetings Join By clicking '
        '"Join", you agree to our Terms of Service and Privacy Statement. Zoom is protected by reCAPTCHA and '
        'their Privacy Policy and Terms of Service apply. ' + FOOTER)
TOOLBAR = [['join audio', False], ['open the participants list pane,[0] particpants', False], ['Leave', False]]


def shown(text, buttons=(), fields=(), leave=False, participants=None):
    return {'text': text, 'buttons': list(buttons), 'fields': list(fields), 'leave': leave,
            'participants': participants}


class PageStateTests(unittest.TestCase):
    def test_the_pages_of_a_guest_who_gets_in(self):
        name = ['input-for-name', 'text', False]
        for what, page in (
            ('opening', shown('Joining Meeting...')),
            ('form', shown(FORM, [['Mute', False], ['Join', True]], [name])),
            ('toolbar', shown("Joining Meeting... Kim's Zoom Meeting Join Audio 0 Participants Leave",
                              TOOLBAR, leave=True, participants=0)),
            ('waiting', shown("Joining Meeting... Kim's Zoom Meeting Host has joined. We've let them know "
                              "you're here. Exit", [['Mute', False], ['Exit', False]])),
            ('toolbar', shown('Connecting It may take a few moments. Join Audio Participants Leave',
                              TOOLBAR, leave=True, participants=0)),
            ('in', shown("Kim's Zoom Meeting Unmute 2 Participants Leave",
                         [['unmute my microphone', False], ['Leave', False]], leave=True, participants=2)),
        ):
            with self.subTest(what=what, text=page['text'][:40]):
                self.assertEqual(page_state(page), (what, None))

    def test_the_waiting_room_is_not_the_meeting_even_with_its_toolbar_in_the_page(self):
        page = shown('Please wait, the meeting host will let you in soon.', TOOLBAR, leave=True, participants=0)
        self.assertEqual(page_state(page), ('waiting', None))

    def test_a_meeting_whose_title_or_chat_says_waiting_room_is_still_the_meeting(self):
        # Seen on 2026-12-20: let in, Smitline went on waiting, for the meeting's title said "waiting room".
        for text in ('Smitline waiting room test\nMute\nLeave', 'Roy: still waiting for the host of the next one'):
            self.assertEqual(page_state(shown(text, TOOLBAR, leave=True, participants=2)), ('in', None))
            self.assertEqual(page_state(shown(text, TOOLBAR, leave=True, participants=0)), ('waiting', None))

    def test_a_waiting_room_with_the_hosts_own_words_is_known_by_zooms_flag(self):
        words = 'Bienvenue au cabinet du docteur Roy. Nous serons à vous dans un instant.'
        for page in (shown(words, [['Leave', False]], leave=True), shown(words),
                     shown(words, TOOLBAR, leave=True, participants=0)):
            self.assertEqual(page_state({**page, 'held': True}), ('waiting', None))
        # A flag left behind does not keep Smitline out of a meeting it is in, nor hide a refusal.
        self.assertEqual(page_state({**shown('Roy', TOOLBAR, leave=True, participants=2), 'held': True}), ('in', None))
        self.assertEqual(page_state({**shown('Host has locked this meeting.'), 'held': True}), ('refused', 'meeting_locked'))

    def test_zooms_refusals_by_what_they_mean(self):
        for kind, text in (
            ('bots_not_allowed', 'Automated bots aren’t allowed to join this meeting.'),
            ('bots_not_allowed', 'If this was a mistake and you are a human, sign in to join the meeting.'),
            ('sign_in_required', 'Sign in to Join'),
            ('sign_in_required', 'Only authenticated users can join from web client'),
            ('sign_in_required', 'This meeting is for authorized participants only'),
            ('browser_not_allowed', 'Unable join from browser, please join using the Zoom desktop client or mobile app.'),
            ('host_declined', 'You have been removed from this meeting by the host.'),
            ('host_declined', 'You are removed by host/co-host from waiting room'),
            ('meeting_locked', 'Host has locked this meeting.'),
            ('meeting_full', 'Meeting capacity has been reached'),
            ('link_invalid', 'This meeting link is invalid (3,001)'),
            ('link_invalid', 'Invalid meeting ID.'),
            ('meeting_over', 'This meeting has been ended by host'),
            ('meeting_over', 'This free Zoom meeting has ended'),
        ):
            with self.subTest(text=text):
                self.assertEqual(page_state(shown(text)), ('refused', kind))

    def test_a_check_of_the_browser_is_not_the_captcha_notice_on_the_form(self):
        for text in ('Zoom needs to review the security of your connection before proceeding.',
                     'Verify you are human by completing the action below.', 'Please check the captcha'):
            self.assertEqual(page_state(shown(text)), ('human_check', None))
        # A host who keeps bots out has refused, also on a page that offers a check.
        self.assertEqual(page_state(shown('Automated bots aren’t allowed to join this meeting. Verify you are human.')),
                         ('refused', 'bots_not_allowed'))
        self.assertEqual(page_state(shown(FORM, fields=[['input-for-name', 'text', False]]))[0], 'form')


# Zoom's pages in small: the form whose Join only looks disabled until it is filled, the toolbar
# that shows for a moment before the waiting room, and the meeting once the host lets Smitline in.
ZOOM = r'''<body><div id="app">Joining Meeting...</div><script>
  const app = document.querySelector('#app'), params = new URLSearchParams(location.search);
  const after = (ms, f) => setTimeout(f, ms);
  window.joins = 0; window.filled = null;
  const passcode = 'Cakcj9', known = params.get('pwd');
  const toolbar = (text, count, off = '') => `<p>${text}</p><button aria-label="join audio">Join Audio</button>`
    + `<button class="footer__btn ${off}" aria-label="open the participants list pane,[${count}] particpants">Participants</button><button>Leave</button>`;
  function form(wrong) {
    const ask = !known || wrong;
    app.innerHTML = `<button>Mute</button><h1>Enter Meeting Info</h1>`
      + (ask ? `Meeting Passcode <input id="input-for-pwd" type="text">` : '') + (wrong ? '<p>Incorrect Password</p>' : '')
      + `Your Name <input id="input-for-name" type="text"><button id="join" class="zm-btn disabled zm-btn--disabled">Join</button>`
      + `<p>Zoom is protected by reCAPTCHA and their Privacy Policy and Terms of Service apply.</p>`;
    const name = document.querySelector('#input-for-name'), code = document.querySelector('#input-for-pwd');
    const join = document.querySelector('#join');
    app.oninput = () => { if (name.value && (!ask || code.value)) join.className = 'zm-btn'; };
    join.onclick = () => {
      if (join.className.includes('disabled')) return;
      window.joins += 1; window.filled = [name.value, code ? code.value : null];
      if (window.deaf && window.joins < window.deaf) return;
      if (ask ? code.value !== passcode : known.length < 11 && known !== passcode) return after(50, () => form(true));
      app.innerHTML = toolbar('Joining Meeting...', 0);
      after(300, () => { app.innerHTML = `<p>Host has joined. We've let them know you're here.</p><button>Mute</button><button>Exit</button>`; });
    };
  }
  window.admit = () => {
    app.innerHTML = toolbar('Connecting It may take a few moments.', 0);
    after(200, () => { app.innerHTML = toolbar('Meeting', 1, 'disabled'); });
    after(500, () => { window.usable = true; app.innerHTML = toolbar('Meeting', 2); });
  };
  after(100, () => form(false));
</script></body>'''


class JoinZoomTests(test_adapters.BrowserCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for name, value in (('POLL_SECONDS', 0.05), ('PRESS_AGAIN_SECONDS', 0.4)):
            patch = mock.patch.object(zoom_join, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    async def serve(self, body):
        await self.page.route('**/*', lambda route: route.fulfill(body=body, content_type='text/html'))

    def join(self, link=LINK, passcode='', **options):
        return asyncio.create_task(join_zoom(self.page, link, passcode, self.stop, self.note, 'Smitline AI', **options))

    def note(self, stage):
        if not self.stages or self.stages[-1] != stage:
            self.stages.append(stage)

    async def until(self, stage, seconds=5):
        async with asyncio.timeout(seconds):
            while stage not in self.stages:
                await asyncio.sleep(0.02)

    async def test_smitline_is_in_only_once_the_host_let_it_in(self):
        await self.serve(ZOOM)
        task = self.join()
        await self.until('waiting_for_admission')
        await asyncio.sleep(0.6)
        self.assertFalse(task.done(), 'the waiting room was taken for the meeting')
        self.assertNotIn('admitted', self.stages)
        await self.page.evaluate('admit()')
        await asyncio.wait_for(task, 5)
        self.assertEqual(self.stages[-2:], ['waiting_for_admission', 'admitted'])
        self.assertTrue(await self.page.evaluate('window.usable'), 'its controls were still greyed out')
        self.assertIn('joining', self.stages)
        self.assertEqual(await self.page.evaluate('[joins, filled]'), [1, ['Smitline AI', None]])

    async def test_a_link_without_the_passcode_says_so_at_once(self):
        # 2026-12-16: the form asked for a passcode, and the browser kept pressing a Join that did
        # nothing until the person gave up.
        await self.serve(ZOOM)
        with self.assertRaises(JoinRefused) as refused:
            await asyncio.wait_for(self.join(BARE_LINK), 5)
        self.assertEqual(refused.exception.kind, 'passcode_needed')
        self.assertNotIsInstance(refused.exception, AuthenticationRequired)
        self.assertEqual(await self.page.evaluate('joins'), 0)

    async def test_a_passcode_given_by_itself_or_in_the_link_is_used(self):
        await self.serve(ZOOM)
        task = self.join(BARE_LINK, 'Cakcj9')
        await self.until('waiting_for_admission')
        self.assertEqual(await self.page.evaluate('filled'), ['Smitline AI', 'Cakcj9'])
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.stages.clear()
        task = self.join(BARE_LINK + '?pwd=Cakcj9')
        await self.until('waiting_for_admission')
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_a_wrong_passcode_says_so(self):
        await self.serve(ZOOM)
        for link, passcode in ((BARE_LINK, 'nope'), (BARE_LINK + '?pwd=nope', '')):
            with self.subTest(link=link), self.assertRaises(JoinRefused) as refused:
                await asyncio.wait_for(self.join(link, passcode), 5)
            self.assertEqual(refused.exception.kind, 'passcode_wrong')

    async def test_join_is_pressed_again_when_zoom_redrew_the_form(self):
        await self.serve(ZOOM.replace('window.joins = 0;', 'window.joins = 0; window.deaf = 2;'))
        task = self.join()
        await self.until('waiting_for_admission')
        self.assertEqual(await self.page.evaluate('joins'), 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_a_meeting_that_shows_no_count_is_joined_once_its_toolbar_stays(self):
        await self.serve('<button>Leave</button><p>Webinar</p>')
        with mock.patch.object(zoom_join, 'TOOLBAR_SETTLE_SECONDS', 0.4):
            await asyncio.wait_for(self.join(), 5)
        self.assertEqual(self.stages, ['admitted'])

    async def test_a_waiting_room_is_known_by_its_page_too(self):
        for page, held in (('<div class="waiting-room-container on-hold-main"><p>Bienvenue</p></div>', True),
                           ('<div class="waiting-room-container" style="display:none"><p>Bienvenue</p></div>', False),
                           ('<p>Bienvenue</p>', False)):
            await self.serve(page)
            await self.page.goto(LINK)
            self.assertEqual((await zoom_join.read(self.page))['held'], held, page)

    async def test_a_waiting_room_in_the_hosts_own_words_is_waited_in(self):
        # Zoom's toolbar without a count, as in a meeting that shows none, and its note of a guest on hold.
        await self.serve('''<body><div id="app"><input id="input-for-name"><button id="join">Join</button></div><script>
          const app = document.querySelector('#app');
          document.querySelector('#join').onclick = () => {
            sessionStorage.setItem('inMeetingListenerBeHold', 'true');
            app.innerHTML = '<p>Bienvenue chez Roy et associés</p><button>Leave</button>';
          };
          window.admit = () => { sessionStorage.setItem('inMeetingListenerBeHold', 'false');
            app.innerHTML = '<button aria-label="join audio">Join Audio</button><button>Leave</button>'; };
        </script></body>''')
        with mock.patch.object(zoom_join, 'TOOLBAR_SETTLE_SECONDS', 0.3):
            task = self.join()
            await self.until('waiting_for_admission')
            await asyncio.sleep(0.8)
            self.assertFalse(task.done())
            self.assertNotIn('admitted', self.stages)
            await self.page.evaluate('admit()')
            await asyncio.wait_for(task, 5)
        self.assertEqual(self.stages[-1], 'admitted')

    async def test_refusals_end_the_join(self):
        await self.serve('<p>Sign in to Join</p>')
        with self.assertRaises(AuthenticationRequired) as refused:
            await asyncio.wait_for(self.join(), 5)
        self.assertEqual(refused.exception.kind, 'sign_in_required')
        await self.page.unroute('**/*')
        await self.serve("<p>Automated bots aren't allowed to join this meeting.</p>")
        with self.assertRaises(JoinRefused) as refused:
            await asyncio.wait_for(self.join(), 5)
        self.assertEqual(refused.exception.kind, 'bots_not_allowed')

    async def test_a_check_of_the_browser_may_clear_by_itself_and_is_never_worked_around(self):
        await self.serve('<p id="check">Zoom needs to review the security of your connection before proceeding.</p>')
        with mock.patch.object(zoom_join, 'HUMAN_CHECK_SECONDS', 0.4), self.assertRaises(JoinRefused) as refused:
            await asyncio.wait_for(self.join(), 5)
        self.assertEqual(refused.exception.kind, 'human_check')
        self.assertEqual(self.stages, ['human_verification_required'])
        self.stages.clear()
        task = self.join()
        await self.until('human_verification_required')
        await self.page.evaluate('document.body.innerHTML = `<button aria-label="open the participants list '
                                 'pane,[3] particpants"></button><button>Leave</button>`')
        await asyncio.wait_for(task, 5)
        self.assertEqual(self.stages[-1], 'admitted')

    async def test_a_page_smitline_does_not_know_is_loaded_once_more_and_then_given_up(self):
        opened = []
        async def answer(route):
            opened.append(route.request.url)
            await route.fulfill(body='<p>Launch Meeting. Having issues with Zoom Client?</p>', content_type='text/html')
        await self.page.route('**/wc/join/**', answer)
        with mock.patch.object(zoom_join, 'RELOAD_AFTER_SECONDS', 0.3), self.assertRaises(JoinFormMissing) as caught:
            await asyncio.wait_for(self.join(opening_limit=0.8), 5)
        self.assertIn('never showed its join form', str(caught.exception))
        self.assertEqual(len(opened), 2)
        self.assertEqual(self.stages, ['opening_meeting'])

    async def test_a_network_that_is_not_up_yet_is_tried_again(self):
        calls, waits = [], []
        class Page:
            async def goto(self, url, **_options):
                calls.append(url)
                if len(calls) < 3:
                    raise RuntimeError('Page.goto: net::ERR_NAME_NOT_RESOLVED at https://zoom.us')
        async def sleep(seconds):
            waits.append(seconds)
        await zoom_join.load(Page(), 'https://zoom.us/wc/join/1', sleep=sleep)
        self.assertEqual((len(calls), waits), (3, [1, 2]))
        calls[:] = ['', '']
        with self.assertRaisesRegex(RuntimeError, 'crashed'):
            class Broken:
                async def goto(self, url, **_options):
                    raise RuntimeError('Page crashed')
            await zoom_join.load(Broken(), 'https://zoom.us/wc/join/1', sleep=sleep)

    async def test_audio_that_joins_by_itself_is_left_muted(self):
        await self.page.set_content('''<button id="mic" aria-label="mute my microphone"
            onclick="this.setAttribute('aria-label', 'unmute my microphone')">mic</button>''')
        await asyncio.wait_for(zoom_join.connect_audio(self.page, self.stop), 5)
        self.assertEqual(await self.page.locator('#mic').get_attribute('aria-label'), 'unmute my microphone')

    async def test_muting_waits_until_zoom_has_followed(self):
        # 2026-12-19: Zoom's label followed a quarter of a second after the press. The second press that
        # came before it waited two seconds for a button that was gone, in every join.
        await self.page.set_content('''<button id="mic" aria-label="mute my microphone">mic</button><script>
          window.presses = 0; let open = true;
          document.querySelector('#mic').onclick = event => {
            window.presses += 1; open = !open; const label = open ? 'mute my microphone' : 'unmute my microphone';
            setTimeout(() => event.target.closest('button').setAttribute('aria-label', label), 300);
          };</script>''')
        loop = asyncio.get_running_loop()
        began = loop.time()
        await asyncio.wait_for(zoom_join.connect_audio(self.page, self.stop), 12)
        self.assertLess(loop.time() - began, 1.5)
        await asyncio.sleep(.5)
        self.assertEqual(await self.page.evaluate('window.presses'), 1)
        self.assertEqual(await self.page.locator('#mic').get_attribute('aria-label'), 'unmute my microphone')

    async def test_audio_that_does_not_join_by_itself_is_asked_for(self):
        await self.page.set_content('''<div id="app"><button id="ask" aria-label="join audio">Audio</button></div><script>
          const app = document.querySelector('#app');
          document.querySelector('#ask').onclick = () => {
            app.innerHTML = '<button id="computer">Join Audio by Computer</button>';
            document.querySelector('#computer').onclick = () => {
              app.innerHTML = '<button aria-label="unmute my microphone">Unmute</button>';
            };
          };</script>''')
        await asyncio.wait_for(zoom_join.connect_audio(self.page, self.stop), 12)
        self.assertEqual(await self.page.locator('button').get_attribute('aria-label'), 'unmute my microphone')


if __name__ == '__main__':
    unittest.main()
