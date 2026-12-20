"""Zoom, Teams, and Google Meet adapters. Add future platforms only through REGISTRY."""
import asyncio
import contextlib
import re
from urllib.parse import urlsplit
from adapters_base import MeetingPlatformAdapter, Capabilities, AuthenticationRequired, GuestRefused
from meeting_urls import platform_for_url, normalize_url
from zoom_controls import accept_host_unmute, microphone_is_muted
from zoom_join import join_zoom, connect_audio, reveal_toolbar

async def visible(locator):
    return await locator.count() > 0 and await locator.first.is_visible()


async def first_visible(locator):
    """The first visible match of a locator, or None."""
    for item in await locator.all():
        with contextlib.suppress(Exception):
            if await item.is_visible():
                return item
    return None


async def until(check, seconds, every=0.1):
    """Ask check() every `every` seconds: True once it is true, False when `seconds` pass first."""
    deadline = asyncio.get_running_loop().time() + seconds
    while True:
        with contextlib.suppress(Exception):
            if await check():
                return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(every)


def text_says(text, phrases):
    return any(phrase in text for phrase in phrases)


async def page_text(page):
    with contextlib.suppress(Exception):
        return (await page.locator('body').inner_text(timeout=1000)).lower()
    return ''


# Seconds a platform gets, once Leave is pressed, to show its confirmation, and then to show that
# Smitline is out (adapters_base.LEAVE_TIMEOUT bounds the whole leave).
LEAVE_CONFIRM_SECONDS = 2.0
LEAVE_OUT_SECONDS = 3.0
# Zoom's camera control: how long it may take to be there once Smitline is in, how long the camera
# may take to follow a press, and how often to press.
ZOOM_CAMERA_READY_SECONDS = 4.0
ZOOM_CAMERA_FOLLOWS_SECONDS = 2.5
ZOOM_CAMERA_TRIES = 3
# Zoom's toolbar button, then the confirmation it opens. A host's confirmation also offers "End
# Meeting for All", which is never clicked.
ZOOM_LEAVE = re.compile(r'^leave(?: meeting)?(?:\s*\([^)]*\))?$', re.I)
ZOOM_CONFIRM_LEAVE = re.compile(r'^leave meeting$', re.I)
# What the Zoom page says once Smitline is out of the meeting; has_ended's words count too.
ZOOM_ENDED = ('meeting has been ended', 'meeting has ended', 'removed by the host',
              'you have been removed')
ZOOM_OUT = ZOOM_ENDED + ('you have left the meeting', 'you left the meeting')
# In the meeting, Zoom's toolbar holds these (hidden ones too: the toolbar hides when idle).
ZOOM_IN_MEETING = re.compile(r'^(?:leave|mute|unmute)\b', re.I)
# Teams' and Google Meet's leave buttons, and what they show once Smitline is out.
TEAMS_LEAVE = re.compile(r'^leave(?:\s|$)', re.I)
TEAMS_OUT = ('meeting has ended', 'you left the meeting', 'you were removed', 'you have been removed',
             'rejoin')
MEET_LEAVE = re.compile(r'^leave(?: call)?(?:\s|$)', re.I)
# Google Meet's ways in: without an account, then into the meeting.
MEET_AS_GUEST = re.compile(r'^(?:continue|join) as (?:a )?guest\b', re.I)
MEET_JOIN = re.compile(r'^(?:ask to join|join now|join anyway)$', re.I)
MEET_OUT = ('the meeting has ended', 'meeting has ended', 'you left the meeting',
            "you've been removed", 'you were removed', 'you have been removed',
            'return to home screen', 'rejoin')

class ZoomAdapter(MeetingPlatformAdapter):
    platform_id = 'zoom'
    capabilities = Capabilities(participant_discovery=True, camera=True)
    async def get_participant_count(self):
        """Everyone in the meeting, the bot included: the participants button says it
        ("open the participants list pane,[3] particpants"), else the open panel's list."""
        button = self.page.get_by_role(
            'button', name=re.compile(r'^open the participants list', re.I), include_hidden=True).first
        with contextlib.suppress(Exception):
            match = re.search(r'\[(\d+)\]', await button.get_attribute('aria-label', timeout=1000) or '')
            if match and int(match[1]) >= 1:
                return int(match[1])
        listed = await self.page.locator('.participants-item__display-name').count()
        return listed or None
    async def get_participant_names(self):
        """Display names in Zoom's participants panel, opened once when it is not showing.
        (Zoom web client markup as Recall.ai's Zoom bot guide reads it, June 2026.)"""
        names = self.page.locator('.participants-item__display-name')
        if not await names.count():
            # Zoom hides its toolbar when idle; pointer movement brings it back.
            viewport = self.page.viewport_size or {'width': 1280, 'height': 720}
            await self.page.mouse.move(viewport['width'] / 2, max(1, viewport['height'] - 8))
            button = self.page.get_by_role(
                'button', name=re.compile(r'^open the participants list', re.I), include_hidden=True).first
            try:
                await button.click(timeout=1500)
            except Exception:
                return []
            for _ in range(20):
                if await names.count():
                    break
                await asyncio.sleep(.1)
        found = []
        for item in await names.all():
            with contextlib.suppress(Exception):
                text = ' '.join((await item.inner_text()).split())
                if text:
                    found.append(text)
        return found
    async def join(self, url, name, passcode=''):
        await join_zoom(self.page, self.normalize_url(url), passcode, self.stop, self.stage, name)
    async def connect_audio(self):
        await connect_audio(self.page, self.stop)
    async def get_microphone_state(self):
        state = await microphone_is_muted(self.page)
        return 'unknown' if state is None else ('muted' if state else 'open')
    async def _set_mute(self, muted):
        desired = 'muted' if muted else 'open'
        if await self.get_microphone_state() == desired:
            return
        label = r'^mute(?: my microphone)?(?:\s*\([^)]*\))?$' if muted else r'^unmute(?: my microphone)?(?:\s*\([^)]*\))?$'
        # Zoom hides its meeting toolbar after a short idle period. The button
        # remains in the accessibility tree, but Playwright cannot click it
        # until pointer movement reveals the controls.
        viewport = self.page.viewport_size or {'width': 1280, 'height': 720}
        await self.page.mouse.move(viewport['width'] / 2, max(1, viewport['height'] - 8))
        buttons = self.page.get_by_role(
            'button', name=re.compile(label, re.I), include_hidden=True)
        for button in await buttons.all():
            if await button.is_visible() and await button.is_enabled():
                try:
                    await button.click(timeout=1500)
                    break
                except Exception:
                    continue
        for _ in range(8):
            if await self.get_microphone_state() == desired:
                return
            await asyncio.sleep(.1)
        # A click can return successfully against a stale Zoom toolbar node
        # without changing the microphone. Verify the state and use Zoom's
        # in-meeting shortcut whenever the click was absent or ineffective.
        await self.page.keyboard.press('Alt+A')
        for _ in range(20):
            if await self.get_microphone_state() == desired:
                return
            await asyncio.sleep(.1)
        raise RuntimeError(f'Zoom microphone could not be confirmed {desired}')
    async def mute(self): await self._set_mute(True)
    async def unmute(self): await self._set_mute(False)
    async def accept_unmute_request(self):
        # The host's "Ask to unmute" is an explicit request, so accepting keeps host mute authoritative.
        return await accept_host_unmute(self.page)
    async def get_camera_state(self):
        return await _camera_state(self.page, zoom=True)
    async def enable_camera(self):
        await self._set_camera(True)
    async def disable_camera(self):
        await self._set_camera(False)
    async def _set_camera(self, enabled):
        desired = 'on' if enabled else 'off'
        other = 'off' if enabled else 'on'
        # Right after Zoom lets someone in, its camera control is not there yet, or does nothing
        # when pressed: wait for it, press it, and press it again if the camera did not follow.
        await until(lambda: self._camera_is(desired, other, 'blocked'), ZOOM_CAMERA_READY_SECONDS)
        label = (
            r'^(?:start video|start my video)(?:\s*\([^)]*\))?$' if enabled
            else r'^(?:stop video|stop my video)(?:\s*\([^)]*\))?$'
        )
        button = self.page.get_by_role('button', name=re.compile(label, re.I), include_hidden=True).first
        for _attempt in range(ZOOM_CAMERA_TRIES):
            if await self._camera_is(desired):
                return
            await self._reveal_toolbar()
            try:
                await button.click(timeout=1500)
            except Exception:
                await self.page.keyboard.press('Alt+V')
            if await until(lambda: self._camera_is(desired, 'blocked'), ZOOM_CAMERA_FOLLOWS_SECONDS):
                break
        if await self._camera_is('blocked'):
            raise RuntimeError('Zoom camera is blocked by meeting policy')
        if not await self._camera_is(desired):
            raise RuntimeError(f'Zoom camera could not be confirmed {desired}')
    async def _camera_is(self, *states):
        return await self.get_camera_state() in states
    async def chat_available(self):
        return await self.page.get_by_role('button', name=re.compile(r'^(open|close) the chat panel$', re.I)).count() > 0
    async def send_chat_message(self, text):
        try:
            if not await visible(self.page.get_by_role('button', name='close the chat panel', exact=True)):
                await self.page.get_by_role('button', name='open the chat panel', exact=True).click(timeout=3000)
            recipient = self.page.get_by_role('button', name=re.compile(r'^Send chat to (Everyone|Meeting Group Chat) please select a receiver$', re.I))
            if not await visible(recipient):
                raise RuntimeError('Cannot confirm meeting-wide chat recipient')
            box = self.page.locator('[contenteditable="true"][role="textbox"], textarea[placeholder*="message" i]').first
            # One line: Enter sends, so a line break could send half a message.
            await box.fill(' | '.join(line.strip() for line in str(text).splitlines() if line.strip()), timeout=3000)
            await box.press('Enter')
        except Exception as error:
            reason = (str(error).splitlines() or [type(error).__name__])[0][:120]
            raise RuntimeError(f'{reason}; chat controls seen: {await self._chat_controls()}') from error
        return {'status': 'submitted', 'delivery_confirmed': False}
    async def _chat_controls(self):
        """Labels of the chat controls on the page, so a failed post says what Zoom showed."""
        seen = []
        for role in ('button', 'textbox', 'combobox'):
            with contextlib.suppress(Exception):
                for item in (await self.page.get_by_role(role).all())[:200]:
                    with contextlib.suppress(Exception):
                        label = await item.get_attribute('aria-label') or await item.inner_text(timeout=200)
                        label = ' '.join(str(label or '').split())[:60]
                        if label and re.search(r'chat|send|everyone|receiver|message|\bto\b', label, re.I) \
                                and label not in seen:
                            seen.append(label)
                    if len(seen) >= 12:
                        return seen
        return seen
    async def has_ended(self):
        body = (await self.page.locator('body').inner_text()).lower()
        return text_says(body, ZOOM_ENDED)
    async def _reveal_toolbar(self):
        await reveal_toolbar(self.page)
    async def _out(self, *, controls=True):
        """The page shows Smitline is no longer in the meeting: Zoom says so, its address left the
        meeting, or (controls) none of the meeting's toolbar is on the page any more."""
        if text_says(await page_text(self.page), ZOOM_OUT):
            return True
        url = (self.page.url or '').lower()
        if '/leave' in url or 'postattendee' in url:
            return True
        if not controls:
            return False
        toolbar = self.page.get_by_role('button', name=ZOOM_IN_MEETING, include_hidden=True)
        return not await toolbar.count()
    async def leave(self):
        """Leave the meeting: the toolbar's Leave, then Leave Meeting in the confirmation Zoom
        shows. Raises unless the page then shows Smitline is out. Once out, returns at once.
        Before, a hidden toolbar or the unanswered confirmation kept the bot in the meeting until
        its browser was killed, and Zoom showed its frozen tile for minutes (2026-11-05)."""
        if await self._out(controls=False):
            return
        confirm = self.page.get_by_role('button', name=ZOOM_CONFIRM_LEAVE)
        for _attempt in range(2):
            await self._reveal_toolbar()
            # Leave Meeting, when the confirmation is open already; the last one, as Zoom draws
            # its popover after the toolbar.
            if not await self._click_confirmation(confirm):
                button = await first_visible(self.page.get_by_role('button', name=ZOOM_LEAVE))
                if button is not None:
                    await button.click(timeout=2000)
                else:
                    await self.page.keyboard.press('Alt+Q')  # Zoom's shortcut, as Alt+A mutes
                # A meeting without the question lets Smitline out at once.
                await until(lambda: self._confirmation_or_out(confirm), LEAVE_CONFIRM_SECONDS)
                await self._click_confirmation(confirm)
            if await until(self._out, LEAVE_OUT_SECONDS):
                return
        raise RuntimeError('Zoom still showed the meeting after Leave and Leave Meeting')
    async def _click_confirmation(self, confirm):
        buttons = [item for item in await confirm.all() if await item.is_visible()]
        if not buttons:
            return False
        await buttons[-1].click(timeout=2000)
        return True
    async def _confirmation_or_out(self, confirm):
        return bool([item for item in await confirm.all() if await item.is_visible()]) or await self._out()

class TeamsAdapter(MeetingPlatformAdapter):
    platform_id = 'teams'
    capabilities = Capabilities(participant_discovery=True, camera=True)
    signed_in_profile = ('teams-connected', 'teams')
    def __init__(self, *args):
        super().__init__(*args)
        from joinly.providers.browser.platforms.teams import TeamsBrowserPlatformController
        self.controller = TeamsBrowserPlatformController()
    async def join(self, url, name, passcode=''):
        self.stage('opening_meeting')
        await self.page.goto(self.normalize_url(url), wait_until='domcontentloaded', timeout=60000)
        submitted = False
        deadline = asyncio.get_running_loop().time() + 600
        while not self.stop.is_set() and asyncio.get_running_loop().time() < deadline:
            body = (await self.page.locator('body').inner_text()).lower()
            if urlsplit(self.page.url).hostname in ('login.microsoftonline.com', 'login.live.com'):
                raise AuthenticationRequired('Teams requires Microsoft sign-in')
            if any(x in body for x in ('anonymous users', 'only people with access')):
                raise AuthenticationRequired('Teams lets only people with access into this meeting', kind='restricted')
            if any(x in body for x in ('sign in to join', 'sign in to this meeting', 'sign in with a different account')):
                raise AuthenticationRequired('Teams requires an authorized Microsoft account')
            if any(x in body for x in ('meeting has ended', 'you were removed', 'you have been removed', 'request to join was denied')):
                raise RuntimeError('Teams meeting ended or admission was denied')
            device_notice = self.page.get_by_role('button', name=re.compile(r'^Continue without audio or video$', re.I))
            if await visible(device_notice):
                await device_notice.click(timeout=3000)
                # Admission still requires a usable microphone in connect_audio.
                continue
            # A lobby may also have a Leave button. Check lobby text first.
            if any(x in body for x in ('someone will let you in', 'waiting for someone', 'please wait', 'waiting in the lobby', 'will let you in when')):
                self.stage('waiting_for_admission')
            elif await visible(self.page.get_by_role('button', name=re.compile(r'^leave(?:\s|$)', re.I))) and await self.get_microphone_state() != 'unknown':
                self.stage('admitted')
                return
            else:
                browser = self.page.get_by_role('button', name=re.compile(r'continue (?:on this browser|in this browser)|join on the web|continue.*web', re.I))
                if await visible(browser):
                    await browser.first.click(timeout=3000)
                field = self.page.locator('input[placeholder*="name" i], input[aria-label*="name" i]')
                if await visible(field): await field.first.fill(name)
                # Camera and microphone are off before admission when controls exist.
                for media in ('camera', 'microphone'):
                    switch = self.page.get_by_role('switch', name=re.compile(media, re.I))
                    if await visible(switch) and await switch.first.is_checked():
                        await switch.first.click(timeout=2000)
                camera = self.page.get_by_role('button', name=re.compile(r'^turn (?:camera|video) off', re.I))
                if await visible(camera): await camera.first.click(timeout=2000)
                if await self.get_microphone_state() == 'open': await self.mute()
                join = self.page.get_by_role('button', name=re.compile(r'^join(?: now| meeting)?$', re.I))
                if not submitted and await visible(join) and await join.first.is_enabled():
                    await join.first.click(timeout=3000)
                    submitted = True
                    self.stage('joining')
            await asyncio.sleep(.5)
        raise RuntimeError('Teams admission timed out or was stopped')
    async def get_microphone_state(self):
        for state, label in [('muted', r'^(?:unmute|turn (?:on )?(?:mic|microphone) on)(?:\b|$)'), ('open', r'^(?:mute|turn (?:off )?(?:mic|microphone) off)(?:\b|$)')]:
            buttons = self.page.get_by_role('button', name=re.compile(label, re.I))
            for button in await buttons.all():
                name = (await button.get_attribute('aria-label') or await button.inner_text()).lower()
                if 'all' not in name and await button.is_visible():
                    return state if await button.is_enabled() else 'blocked'
        return 'unknown'
    async def _set_mute(self, muted):
        desired = 'muted' if muted else 'open'
        if await self.get_microphone_state() == desired: return
        label = r'^mute(?: (?:mic|microphone))?(?:\s*\([^)]*\))?$' if muted else r'^unmute(?: (?:mic|microphone))?(?:\s*\([^)]*\))?$'
        button = self.page.get_by_role('button', name=re.compile(label, re.I))
        if await button.count() != 1 or not await button.is_enabled():
            raise RuntimeError('Teams microphone control is missing or blocked')
        await button.click(timeout=3000)
        for _ in range(10):
            if await self.get_microphone_state() == desired: return
            await asyncio.sleep(.1)
        raise RuntimeError('Teams microphone is unavailable or blocked by meeting policy')
    async def mute(self): await self._set_mute(True)
    async def unmute(self): await self._set_mute(False)
    async def get_camera_state(self):
        return await _camera_state(self.page, zoom=False)
    async def enable_camera(self):
        await self._set_camera(True)
    async def disable_camera(self):
        await self._set_camera(False)
    async def _set_camera(self, enabled):
        desired = 'on' if enabled else 'off'
        if await self.get_camera_state() == desired:
            return
        switch = self.page.get_by_role('switch', name=re.compile(r'camera|video', re.I))
        if await visible(switch):
            checked = await switch.first.is_checked()
            if checked != enabled:
                await switch.first.click(timeout=2000)
        else:
            label = (
                r'^turn (?:camera|video) on(?:\s*\([^)]*\))?$' if enabled
                else r'^turn (?:camera|video) off(?:\s*\([^)]*\))?$'
            )
            button = self.page.get_by_role('button', name=re.compile(label, re.I)).first
            if await visible(button):
                await button.click(timeout=2000)
            elif await button.count() and not await button.is_enabled():
                raise RuntimeError('Teams camera is blocked by meeting policy')
            else:
                raise RuntimeError('Teams camera control is missing')
        for _ in range(20):
            actual = await self.get_camera_state()
            if actual == desired:
                return
            if actual == 'blocked':
                raise RuntimeError('Teams camera is blocked by meeting policy')
            await asyncio.sleep(.1)
        raise RuntimeError(f'Teams camera could not be confirmed {desired}')
    async def connect_audio(self):
        await self.mute()
    async def chat_available(self):
        return await visible(self.page.get_by_role('button', name=re.compile(r'^chat', re.I)))
    async def send_chat_message(self, text):
        if not await self.chat_available(): raise RuntimeError('Teams meeting chat is unavailable')
        await self.controller.send_chat_message(self.page, text)
        return {'status': 'submitted', 'delivery_confirmed': False}
    async def has_ended(self):
        body = (await self.page.locator('body').inner_text()).lower()
        return text_says(body, TEAMS_OUT)
    async def _out(self):
        """Teams says Smitline left (or the meeting ended), or its Leave button is gone."""
        if text_says(await page_text(self.page), TEAMS_OUT):
            return True
        return not await self.page.get_by_role('button', name=TEAMS_LEAVE, include_hidden=True).count()
    async def leave(self):
        """Leave, and raise unless Teams then shows Smitline left. Once out, returns at once."""
        if await self._out():
            return
        problem = None
        try:
            await self.controller.leave(self.page)
        except Exception as error:
            problem = error
        if not await until(self._out, LEAVE_OUT_SECONDS):
            detail = f': {(str(problem).splitlines() or [""])[0][:120]}' if problem else ''
            raise RuntimeError(f'Teams still showed the meeting after Leave{detail}')
    async def get_participant_count(self):
        # Read only the meeting toolbar, never chat text or lobby roster entries.
        buttons = self.page.get_by_role('button', name=re.compile(r'^(?:people|participants|show participants)\b', re.I))
        for button in await buttons.all():
            if not await button.is_visible():
                continue
            label = await button.get_attribute('aria-label') or await button.inner_text()
            match = re.fullmatch(r'(?:people|participants|show participants)\s*\(?\s*(\d+)\s*\)?', label.strip(), re.I)
            if match and int(match[1]) >= 1:
                return int(match[1])
        return None
    async def get_active_speaker(self): return self.controller.active_speaker
    async def get_participant_names(self):
        return [participant.name for participant in await self.controller.get_participants(self.page)]

class MeetAdapter(MeetingPlatformAdapter):
    platform_id = 'meet'
    capabilities = Capabilities(participant_discovery=True, camera=True)
    signed_in_profile = ('google-connected', 'google')
    def __init__(self, *args):
        super().__init__(*args)
        from joinly.providers.browser.platforms.google_meet import GoogleMeetBrowserPlatformController
        self.controller = GoogleMeetBrowserPlatformController()
    async def join(self, url, name, passcode=''):
        self.stage('opening_meeting')
        await self.page.goto(self.normalize_url(url), wait_until='domcontentloaded', timeout=60000)
        submitted = False
        deadline = asyncio.get_running_loop().time() + 600
        while not self.stop.is_set() and asyncio.get_running_loop().time() < deadline:
            host = (urlsplit(self.page.url).hostname or '').lower()
            if host in ('accounts.google.com', 'accounts.youtube.com', 'login.google.com'):
                raise AuthenticationRequired('Google Meet requires Google sign-in')
            if host in ('calendar.google.com', 'workspace.google.com', 'stream.meet.google.com'):
                raise RuntimeError('Unsupported Google Meet event or webinar variant')
            body = (await self.page.locator('body').inner_text()).lower()
            if any(x in body for x in ('only people invited by the host', 'this meeting is restricted')):
                raise AuthenticationRequired('Google Meet lets only invited people into this meeting',
                                             kind='restricted')
            # Meet offers a guest's way in beside its sign-in ("Continue as guest", "Or sign in to
            # join"), so a page that has one is not asking for an account (2026-12-19).
            guest = self.page.get_by_role('button', name=MEET_AS_GUEST)
            if await visible(guest):
                with contextlib.suppress(Exception):  # a page that moved on is read again
                    await guest.first.click(timeout=3000)
                await asyncio.sleep(.5)
                continue
            if (any(x in body for x in ('sign in to join', 'you need to sign in', 'sign in to continue'))
                    and not await visible(self.page.get_by_role('button', name=MEET_JOIN))):
                raise AuthenticationRequired('Google Meet requires an authorized Google account')
            if "you can't join this video call" in body or 'you cannot join this video call' in body:
                if await self._signed_in_ui():
                    raise RuntimeError('Google Meet meeting ended or admission was denied')
                # Google's own refusal of a guest (it also says "Your meeting is safe"), not a
                # sign-in page: say what happened. A connected Google account is still the way in.
                raise GuestRefused(
                    "Google Meet turned away Smitline's guest join (Google said: You can't join this "
                    'video call). Connect a Google account for Meet and try again, or use a Zoom or '
                    'Teams link.')
            if any(x in body for x in (
                'the meeting has ended', 'you were removed', 'you have been removed',
                "you've been removed", 'return to home screen',
            )) and not any(x in body for x in ('asking to be let in', 'lets you in')):
                raise RuntimeError('Google Meet meeting ended or admission was denied')
            for label in (
                r'^got it$',
                r'^continue without microphone(?: and camera)?$',
                r'^continue without camera$',
                r'^dismiss$',
            ):
                notice = self.page.get_by_role('button', name=re.compile(label, re.I))
                if await visible(notice):
                    await notice.first.click(timeout=3000)
                    break
            if any(x in body for x in (
                'asking to be let in', "you'll join when", 'someone lets you in',
                'waiting for the host', 'waiting to be let in', 'knocking',
            )):
                self.stage('waiting_for_admission')
            elif (
                await visible(self.page.get_by_role('button', name=re.compile(r'^leave(?: call)?(?:\s|$)', re.I)))
                and await self.get_microphone_state() != 'unknown'
            ):
                self.stage('admitted')
                with contextlib.suppress(Exception):
                    await self.controller._setup_active_speaker_observer(self.page)
                return
            else:
                field = self.page.get_by_placeholder(re.compile('name', re.I))
                if await visible(field):
                    await field.first.fill(name)
                if await self.get_camera_state() == 'on':
                    camera_off = self.page.get_by_role(
                        'button', name=re.compile(r'^turn off camera(?:\s*\([^)]*\))?$', re.I))
                    if await visible(camera_off):
                        with contextlib.suppress(Exception):
                            await camera_off.first.click(timeout=2000)
                if await self.get_microphone_state() == 'open':
                    mic_off = self.page.get_by_role(
                        'button', name=re.compile(r'^turn off (?:mic|microphone)\b', re.I))
                    if await visible(mic_off):
                        with contextlib.suppress(Exception):
                            await mic_off.first.click(timeout=2000)
                join = self.page.get_by_role('button', name=MEET_JOIN)
                if not submitted and await visible(join) and await join.first.is_enabled():
                    await join.first.click(timeout=3000)
                    submitted = True
                    self.stage('joining')
            await asyncio.sleep(.5)
        raise RuntimeError('Google Meet admission timed out or was stopped')
    async def _signed_in_ui(self):
        account = self.page.locator(
            'a[aria-label*="Google Account" i], img[alt*="Google Account" i], a[href*="SignOutOptions"]')
        return await visible(account)
    async def get_microphone_state(self):
        pairs = (
            ('muted', r'^turn on (?:mic|microphone)\b'),
            ('open', r'^turn off (?:mic|microphone)\b'),
        )
        for state, label in pairs:
            buttons = self.page.get_by_role('button', name=re.compile(label, re.I))
            for button in await buttons.all():
                name = (await button.get_attribute('aria-label') or await button.inner_text()).lower()
                if 'all' not in name and await button.is_visible():
                    return state if await button.is_enabled() else 'blocked'
        return 'unknown'
    async def _set_mute(self, muted):
        desired = 'muted' if muted else 'open'
        if await self.get_microphone_state() == desired:
            return
        label = r'^turn off (?:mic|microphone)\b' if muted else r'^turn on (?:mic|microphone)\b'
        button = self.page.get_by_role('button', name=re.compile(label, re.I))
        if await button.count() != 1 or not await button.is_enabled():
            raise RuntimeError('Google Meet microphone control is missing or blocked')
        await button.click(timeout=3000)
        for _ in range(10):
            if await self.get_microphone_state() == desired:
                return
            await asyncio.sleep(.1)
        raise RuntimeError('Google Meet microphone is unavailable or blocked by meeting policy')
    async def mute(self): await self._set_mute(True)
    async def unmute(self): await self._set_mute(False)
    async def get_camera_state(self):
        pairs = (
            ('off', r'^turn on camera(?:\s*\([^)]*\))?$'),
            ('on', r'^turn off camera(?:\s*\([^)]*\))?$'),
        )
        for state, label in pairs:
            buttons = self.page.get_by_role('button', name=re.compile(label, re.I))
            for button in await buttons.all():
                if not await button.is_visible():
                    continue
                name = (await button.get_attribute('aria-label') or await button.inner_text()).lower()
                if 'all' in name:
                    continue
                if not await button.is_enabled():
                    return 'blocked'
                return state
        return 'unknown'
    async def enable_camera(self):
        await self._set_camera(True)
    async def disable_camera(self):
        await self._set_camera(False)
    async def _set_camera(self, enabled):
        desired = 'on' if enabled else 'off'
        if await self.get_camera_state() == desired:
            return
        label = (
            r'^turn on camera(?:\s*\([^)]*\))?$' if enabled
            else r'^turn off camera(?:\s*\([^)]*\))?$'
        )
        button = self.page.get_by_role('button', name=re.compile(label, re.I)).first
        if await visible(button):
            await button.click(timeout=2000)
        elif await button.count() and not await button.is_enabled():
            raise RuntimeError('Google Meet camera is blocked by meeting policy')
        else:
            raise RuntimeError('Google Meet camera control is missing')
        for _ in range(20):
            actual = await self.get_camera_state()
            if actual == desired:
                return
            if actual == 'blocked':
                raise RuntimeError('Google Meet camera is blocked by meeting policy')
            await asyncio.sleep(.1)
        raise RuntimeError(f'Google Meet camera could not be confirmed {desired}')
    async def connect_audio(self):
        await self.mute()
    async def chat_available(self):
        if await visible(self.page.locator("textarea[placeholder*='Send a message']")):
            return True
        return await visible(self.page.get_by_role('button', name=re.compile(r'^chat\b', re.I)))
    async def send_chat_message(self, text):
        if not await self.chat_available():
            raise RuntimeError('Google Meet meeting chat is unavailable')
        await self.controller.send_chat_message(self.page, text)
        return {'status': 'submitted', 'delivery_confirmed': False}
    async def has_ended(self):
        body = (await self.page.locator('body').inner_text()).lower()
        return text_says(body, MEET_OUT)
    async def _out(self):
        """Meet says Smitline left (or the meeting ended), or its Leave call button is gone."""
        if text_says(await page_text(self.page), MEET_OUT):
            return True
        return not await self.page.get_by_role('button', name=MEET_LEAVE, include_hidden=True).count()
    async def get_participant_count(self):
        buttons = self.page.get_by_role(
            'button', name=re.compile(r'^(?:people|show everyone|participants)\b', re.I))
        for button in await buttons.all():
            if not await button.is_visible():
                continue
            label = await button.get_attribute('aria-label') or await button.inner_text()
            match = re.fullmatch(
                r'(?:people|show everyone|participants)\s*\(?\s*(\d+)\s*\)?', label.strip(), re.I)
            if match and int(match[1]) >= 1:
                return int(match[1])
        return None
    async def leave(self):
        """Leave, and raise unless Meet then shows Smitline left. Once out, returns at once."""
        if await self._out():
            return
        # Meet can hide its toolbar while the pointer is still.
        viewport = self.page.viewport_size or {'width': 1280, 'height': 720}
        await self.page.mouse.move(viewport['width'] / 2, max(1, viewport['height'] - 8))
        problem = None
        try:
            await self.controller.leave(self.page)
        except Exception as error:
            problem = error
        if not await until(self._out, LEAVE_OUT_SECONDS):
            detail = f': {(str(problem).splitlines() or [""])[0][:120]}' if problem else ''
            raise RuntimeError(f'Google Meet still showed the meeting after Leave call{detail}')
    async def get_active_speaker(self):
        return self.controller.active_speaker
    async def get_participant_names(self):
        return [participant.name for participant in await self.controller.get_participants(self.page)]

REGISTRY = {'zoom': ZoomAdapter, 'teams': TeamsAdapter, 'meet': MeetAdapter}

def create_adapter(url, page, stop, stage):
    return REGISTRY[platform_for_url(url)](page, stop, stage)


async def _camera_state(page, *, zoom):
    if zoom:
        pairs = (
            ('off', r'^(?:start video|start my video)(?:\s*\([^)]*\))?$'),
            ('on', r'^(?:stop video|stop my video)(?:\s*\([^)]*\))?$'),
        )
    else:
        pairs = (
            ('off', r'^turn (?:camera|video) on(?:\s*\([^)]*\))?$'),
            ('on', r'^turn (?:camera|video) off(?:\s*\([^)]*\))?$'),
        )
        switch = page.get_by_role('switch', name=re.compile(r'camera|video', re.I))
        if await visible(switch):
            try:
                checked = await switch.first.is_checked()
            except Exception:
                return 'unknown'
            enabled = await switch.first.is_enabled()
            if not enabled:
                return 'blocked'
            return 'on' if checked else 'off'
    for state, label in pairs:
        buttons = page.get_by_role('button', name=re.compile(label, re.I), include_hidden=zoom)
        for button in await buttons.all():
            try:
                if zoom:
                    name = (await button.get_attribute('aria-label') or await button.inner_text()).lower()
                    if 'all' in name:
                        continue
                else:
                    if not await button.is_visible():
                        continue
                    name = (await button.get_attribute('aria-label') or await button.inner_text()).lower()
                    if 'all' in name:
                        continue
                if not await button.is_enabled():
                    return 'blocked'
                return state
            except Exception:
                continue
    return 'unknown'
