"""Getting into a Zoom meeting from its web page, and knowing when Smitline is really in.

A guest goes through these pages (Zoom's web client 7.2, watched on 2026-12-19):

1. "Joining Meeting..." while it loads, then the form: a name, and the passcode when the link has
   none. Join looks disabled until both are filled, but only its style says so.
2. After Join, the meeting's own toolbar for about a second, Leave and microphone included, with
   "[0] participants" on it, and only then the waiting room ("We've let them know you're here").
   Taking that toolbar for the meeting had Smitline report itself live, and start the voice, in
   front of a closed door.
3. Once let in, "Connecting", the toolbar with [0] again and its controls greyed out, and then the
   meeting. Zoom counts everyone in it, Smitline too, so a count of at least one on a toolbar that
   works is what being in looks like.

Any of these pages can be a refusal instead (REFUSALS, in Zoom's own words): each one ends the join
at once with how Zoom refused (adapters_base.JoinRefused), so the person who asked learns why and
what to do, and is not left waiting on a page nobody reads.
"""
import asyncio
import re

from adapters_base import AuthenticationRequired, JoinRefused, wake_controls
from zoom_controls import microphone_is_muted

# How long Zoom's page may go on showing nothing Smitline knows before it is loaded once more, and
# before joining counts as failed. The browser used to wait the full ten minutes, and the person who
# asked for the meeting gave up first (2026-12-16: twice, after 2 and 1 minutes, with nothing to say
# why).
RELOAD_AFTER_SECONDS = 30
OPENING_LIMIT_SECONDS = 75
# After Join, how long Zoom may take to show the waiting room, the meeting or a refusal.
JOINING_LIMIT_SECONDS = 90
# Join is pressed again when the form just stays (Zoom redraws it while it looks for devices).
PRESS_AGAIN_SECONDS = 8
MAX_PRESSES = 3
# Waiting to be let in, or for the host to start.
ADMISSION_LIMIT_SECONDS = 600
# A meeting that shows no count of participants (a webinar, a host's setting) is joined once its
# toolbar has stood this long without the waiting room.
TOOLBAR_SETTLE_SECONDS = 8
# A check of the browser (Zoom's "review the security of your connection") often clears by itself.
# One that stays needs a person, and Smitline does not try to get past it.
HUMAN_CHECK_SECONDS = 25
POLL_SECONDS = 0.5
LOAD_TRIES = 3

# What the page shows, read in one go so that its parts belong together: its text, its buttons
# (label, looks disabled, visible), its text fields, whether it has the meeting's Leave button, and
# how many participants Zoom counts (null when it shows no count; 0 while that control is greyed out),
# and whether Zoom holds this guest in the waiting room (its web client notes it in the page's session
# storage, true while the host has not let them in, and shows a page of its own).
READ_PAGE = r'''() => {
  const shown = e => {
    const box = e.getBoundingClientRect(), style = getComputedStyle(e);
    return box.width > 0 && box.height > 0 && style.visibility !== 'hidden' && style.display !== 'none';
  };
  const label = e => (e.getAttribute('aria-label') || e.innerText || '').replace(/\s+/g, ' ').trim();
  const off = e => !!e.disabled || e.getAttribute('aria-disabled') === 'true'
    || /(^|[\s_-])disabled(\s|$)/.test(e.getAttribute('class') || '');
  const buttons = [...document.querySelectorAll('button, [role=button]')];
  let participants = null;
  for (const button of buttons) {
    const count = label(button).match(/participants?\b.*?\bpane\b[^\d]*(\d+)/i);
    if (count) participants = Math.max(participants || 0, off(button) ? 0 : Number(count[1]));
  }
  let held = [...document.querySelectorAll('.waiting-room-container')].some(shown);
  try {
    held = held || ['inMeetingListenerBeHold', 'isOnHold']
      .some(name => /^"?(?:true|1)"?$/.test(sessionStorage.getItem(name) || ''));
  } catch (error) { /* no storage */ }
  return {
    held,
    text: (document.body ? document.body.innerText : '').slice(0, 20000),
    buttons: buttons.filter(shown).slice(0, 60).map(e => [label(e).slice(0, 120), off(e)]),
    fields: [...document.querySelectorAll('input')].filter(shown)
      .map(e => [e.id || '', e.type || '', !!e.value]),
    leave: buttons.some(e => /^leave\b/i.test(label(e))),
    participants,
  };
}'''

NAME_FIELD = '#input-for-name, #inputname'
PASSCODE_FIELD = '#input-for-pwd, #inputpasscode, input[type="password"]'
NAME_IDS = frozenset({'input-for-name', 'inputname'})
PASSCODE_IDS = frozenset({'input-for-pwd', 'inputpasscode'})

# Zoom's own words (the strings of its web client), by what they mean. Lower case, with plain
# apostrophes; the first match wins.
HUMAN_CHECK = ('verify you are human', 'not a robot', 'review the security of your connection',
               'check captcha', 'check the captcha', 'input captcha', 'captcha wrong')
REFUSALS = (
    ('bots_not_allowed', ("bots aren't allowed", 'bots are not allowed', 'if this was a mistake and you are a human')),
    ('sign_in_required', ('sign in to join', 'only authenticated users can join',
                          'allow unauthenticated users to join', 'switch account with authorized email',
                          'an email address that is authorized to join',
                          'for authorized participants only', 'for authorized attendees only',
                          'requires zoom for government authentication')),
    ('browser_not_allowed', ('unable join from browser', 'unable to join from browser',
                             "can't join meetings from browser", 'web client is blocked by',
                             'encrypted meetings are not supported on the browser')),
    ('host_declined', ('you have been removed', 'you were removed', 'you are removed by host',
                       'previously removed by the host')),
    ('meeting_locked', ('host has locked this',)),
    ('meeting_full', ('capacity has been reached', "at the host's allowed capacity",
                      'reached the maximum number of')),
    ('link_invalid', ('meeting link is invalid', 'invalid meeting id', 'meeting id is not valid',
                      'meeting does not exist', 'meeting number is not found',
                      'meeting is not available', 'meeting has expired')),
    ('meeting_over', ('meeting has been ended', 'meeting has ended', 'webinar has been ended',
                      'conference has been ended')),
)
PASSCODE_WRONG = ('incorrect password', 'incorrect passcode', 'passcode is wrong', 'passcode wrong',
                  'enter a valid passcode')
WAITING = ("let them know you're here", 'waiting for the host', 'wait for the host',
           'host will let you in', 'host will admit you', 'meeting has not started',
           'waiting room', 'the webinar will begin soon', 'the host lost connection',
           'host has another meeting in progress')
# Over the toolbar while Zoom is still on its way in.
CONNECTING = ('joining meeting', 'connecting to the meeting', 'it may take a few moments')


class JoinFormMissing(RuntimeError):
    """Zoom's page never showed the form to join with (name, passcode, Join)."""


def _says(text, phrases):
    return any(phrase in text for phrase in phrases)


def _plain(text):
    return re.sub(r'\s+', ' ', str(text or '')).replace('’', "'").lower()


def page_state(page):
    """What Zoom's page is, from READ_PAGE: ('refused', kind), or one of human_check, waiting,
    in, toolbar (the meeting's toolbar, but Zoom counts nobody in it yet), terms, form, opening."""
    text = _plain(page.get('text'))
    # A refusal first: it is final, also on a page that offers a person a check to get past it.
    for kind, phrases in REFUSALS:
        if _says(text, phrases):
            return 'refused', kind
    if _says(text, HUMAN_CHECK):
        return 'human_check', None
    # A toolbar that counts people is the meeting, whatever else the page says: its title or a chat
    # message can say "waiting room" too. A host can write the waiting room's own text, in any language,
    # so how Zoom marks that page counts as well as its words.
    counted = bool(page.get('leave')) and (page.get('participants') or 0) >= 1
    if not counted and (_says(text, WAITING) or page.get('held')):
        return 'waiting', None
    if any(re.fullmatch(r'i agree', name, re.I) for name, _off in page.get('buttons') or ()):
        return 'terms', None
    if counted:
        return 'in', None
    if page.get('leave'):
        return 'toolbar', None
    if any(field[0] in NAME_IDS for field in page.get('fields') or ()):
        return 'form', None
    return 'opening', None


def _wants_passcode(page):
    return any(field[0] in PASSCODE_IDS or field[1] == 'password' for field in page.get('fields') or ())


def _join_ready(page):
    return any(name.lower() == 'join' and not off for name, off in page.get('buttons') or ())


async def load(page, url, *, tries=LOAD_TRIES, sleep=asyncio.sleep):
    """Open the address, again after a network error: a machine that has just started may not have
    its network up for a second or two."""
    for attempt in range(tries):
        try:
            await page.goto(url, wait_until='domcontentloaded', timeout=45000)
            return
        except Exception as error:
            if attempt == tries - 1 or 'net::ERR_' not in str(error):
                raise
            await sleep(1 + attempt)


async def read(page):
    """READ_PAGE's answer; an empty page while Zoom is moving to the next one."""
    try:
        return await page.evaluate(READ_PAGE) or {}
    except Exception as error:
        if 'context was destroyed' in str(error) or 'navigat' in str(error).lower():
            return {}
        raise


async def join_zoom(page, url, passcode, stop, stage, participant_name='Smitline AI', *,
                    opening_limit=None, sleep=asyncio.sleep, clock=None):
    """Join as a guest, and return once Smitline is in the meeting. Raises JoinRefused (or
    AuthenticationRequired, for a sign-in) when Zoom keeps it out, JoinFormMissing when its page
    never shows the form, RuntimeError when nobody lets it in or the meeting is stopped."""
    from meeting_urls import zoom_passcode
    passcode = passcode or zoom_passcode(url)
    url = re.sub(r'/j/(\d+)', r'/wc/join/\1', url)
    clock = clock or asyncio.get_running_loop().time
    opening_limit = OPENING_LIMIT_SECONDS if opening_limit is None else opening_limit
    await load(page, url, sleep=sleep)
    started = since = clock()   # since when the page has been what it is now
    last = None
    presses, pressed, reloaded = 0, None, False
    while not stop.is_set() and clock() - started < ADMISSION_LIMIT_SECONDS:
        shown = await read(page)
        now = clock()
        what, kind = page_state(shown)
        if what != last:
            last, since = what, now
        stood = now - since
        if what == 'refused':
            if kind == 'sign_in_required':
                raise AuthenticationRequired('Zoom lets only signed-in people into this meeting')
            raise JoinRefused(f'Zoom: {kind.replace("_", " ")}', kind=kind)
        if what == 'human_check':
            stage('human_verification_required')
            if stood >= HUMAN_CHECK_SECONDS:
                raise JoinRefused('Zoom asked for a check that only a person can do', kind='human_check')
        elif what == 'in':
            stage('admitted')
            return
        elif what == 'waiting':
            stage('waiting_for_admission')
        elif what == 'terms':
            stage('terms_acceptance_required')
        elif what == 'toolbar':
            if (shown.get('participants') is None and stood >= TOOLBAR_SETTLE_SECONDS
                    and not _says(_plain(shown.get('text')), CONNECTING)):
                stage('admitted')
                return
            if stood >= JOINING_LIMIT_SECONDS:
                raise RuntimeError(f'Zoom was still connecting after {JOINING_LIMIT_SECONDS} seconds')
        elif what == 'form':
            if presses and _says(_plain(shown.get('text')), PASSCODE_WRONG):
                raise JoinRefused('Zoom did not accept the passcode', kind='passcode_wrong')
            if _wants_passcode(shown) and not passcode:
                # A link with a passcode shows no passcode field, so the link had none.
                raise JoinRefused('Zoom asks for a passcode, and the link has none', kind='passcode_needed')
            if not presses or now - pressed >= PRESS_AGAIN_SECONDS:
                if presses >= MAX_PRESSES:
                    raise RuntimeError('Zoom did not react to its Join button')
                if await press_join(page, participant_name, passcode, sleep=sleep):
                    presses, pressed = presses + 1, clock()
                    stage('joining')
                elif stood >= opening_limit:
                    raise RuntimeError('Zoom kept its Join button disabled')
        elif not presses:
            stage('opening_meeting')
            if stood >= opening_limit:
                raise JoinFormMissing(f'Zoom never showed its join form in {opening_limit:g} seconds')
            if stood >= RELOAD_AFTER_SECONDS and not reloaded:
                reloaded = True
                await load(page, url, sleep=sleep)
        elif stood >= JOINING_LIMIT_SECONDS:
            raise RuntimeError(f'Zoom showed neither the meeting nor its waiting room {JOINING_LIMIT_SECONDS} '
                               'seconds after Join')
        await sleep(POLL_SECONDS)
    raise RuntimeError('Zoom admission timed out or was stopped')


async def press_join(page, name, passcode, *, sleep=asyncio.sleep, wait=3.0):
    """Fill the form and press Join; False when Zoom still shows Join as disabled, or redrew the
    form meanwhile (the caller looks at the page again)."""
    try:
        await page.locator(NAME_FIELD).first.fill(name, timeout=3000)
        field = page.locator(PASSCODE_FIELD).first
        if passcode and await field.is_visible():
            await field.fill(passcode, timeout=3000)
        for _ in range(max(1, round(wait / 0.2))):
            if _join_ready(await read(page)):
                # Not by position: the form moves while Zoom looks for a camera.
                await page.get_by_role('button', name=re.compile(r'^join$', re.I)).first.click(timeout=4000)
                return True
            await sleep(0.2)
    except Exception as error:
        if type(error).__name__ != 'TimeoutError':
            raise
    return False


async def connect_audio(page, stop):
    """Join computer audio, and leave the microphone muted (the voice opens it to speak)."""
    by_computer = page.get_by_role(
        'button', name=re.compile(r'join audio by computer|join (?:with )?computer audio', re.I)).first
    join_audio = page.get_by_role('button', name=re.compile(r'^join audio$', re.I)).first
    mute = page.get_by_role('button', name=re.compile(r'^mute(?: my microphone)?(?:\s*\([^)]*\))?$', re.I)).first
    silent = 0   # seconds without a microphone control: audio is not joined
    for _ in range(90):
        if stop.is_set():
            raise RuntimeError('Stopped before audio connected')
        muted = await microphone_is_muted(page)
        if muted:
            return
        await wake_controls(page)
        try:
            if await by_computer.is_visible():
                await by_computer.click(timeout=2000)
            elif muted is False:
                await mute.click(timeout=2000)
                # The label follows a moment later. Pressed again before that, the microphone opened
                # again, or the press waited two seconds for a button that was gone.
                for _look in range(15):
                    if await microphone_is_muted(page):
                        return
                    await asyncio.sleep(.1)
                continue
            else:
                silent += 1
                # Zoom joins audio by itself a moment after letting someone in; ask only if not.
                if silent >= 4 and await join_audio.is_visible():
                    silent = 0
                    await join_audio.click(timeout=2000)
        except Exception as error:
            if type(error).__name__ != 'TimeoutError':
                raise
        await asyncio.sleep(1)
    raise RuntimeError('Zoom computer audio could not be enabled')
