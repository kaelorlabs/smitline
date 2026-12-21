"""What a meeting page shows while Smitline tries to get in: enough to tell why it never did.

A meeting machine is deleted after its meeting, and when the browser could not get in, nobody can
look at the page any more. So while the browser is not in the meeting yet, the bridge notes now and
then what the page is (describe_page) in the meeting's archive and on /health, and once more when
joining fails. Only the page's shape is kept: its host, its path with ids taken out, its title,
the labels of the buttons on it and how many text fields it has. The path keeps only the words
meeting platforms build their paths from (wc, join, meetup-join, ...): a meeting's id or code, a
personal link's name and a link's query stay out. The page's title stays out too (Meet and Zoom put
the meeting's name in it), and so does a button label that could name someone (an account's name
and address), besides anything ops_log.scrub takes out.

What the page says (page_says) goes into the meeting's own archive alone, where its transcript would
be: never on /health, so never in a log. It is what tells a page Smitline does not know yet.
"""
import asyncio
import re
from urllib.parse import urlsplit

from ops_log import scrub

# How often a page that has not let the browser in yet is noted, and how long reading it may take.
JOIN_NOTE_SECONDS = 30.0
READ_SECONDS = 3.0
MAX_BUTTONS = 12
MAX_FRAMES = 5
SAYS_LIMIT = 300
LABEL_LIMIT = 40
# The words Zoom, Teams, Google Meet and Daily build their pages' paths from, and those of the
# human checks they show (a captcha in a frame says why a join stopped). Any other part of a path (a
# meeting's id or code, a personal link's name, a Teams thread) is shown as '…'.
PATH_WORDS = frozenset({
    '_', '_#', 'app', 'apps', 'calendar', 'dl', 'error', 'home', 'j', 'join', 'l', 'landing', 'launch',
    'launcher', 'launcher.html', 'leave', 'login', 'lookup', 'meet', 'meeting', 'meetings', 'meetup-join',
    'my', 'postattendee', 's', 'signin', 'start', 'v2', 'w', 'wc', 'web', 'webinar',
    'anchor', 'api', 'api2', 'bframe', 'captcha', 'challenge', 'enterprise', 'hcaptcha', 'recaptcha',
    'turnstile',
})
# A Google Meet code (abc-defg-hij), wherever it shows.
_MEET_CODE = re.compile(r'\b[a-z]{3}-[a-z]{4}-[a-z]{3}\b')


def page_place(url):
    """'host/path' of a page, its ids replaced with '…' and its query and fragment left out."""
    try:
        parts = urlsplit(str(url or ''))
    except ValueError:
        return None
    if not parts.hostname:
        return scrub(url, 60) if url else None
    path = '/'.join(part if not part or part.lower() in PATH_WORDS else '…' for part in parts.path.split('/'))
    return f'{parts.hostname}{path}'.rstrip('/')[:120]


def button_label(label):
    """A button's label as it may be logged, or None: a label that could name someone (a signed-in
    account's "Google Account: Name (address)") is left out."""
    label = scrub(label, LABEL_LIMIT)
    if not label or any(mark in label for mark in (':', '@', '(', '<email>')):
        return None
    return _MEET_CODE.sub('…', label)


async def describe_page(page, *, timeout=READ_SECONDS):
    """The page's shape (see the module's docstring), or {'unreadable': why} when it could not be
    read in time. Never raises: a meeting never fails over a note about its page."""
    try:
        return await asyncio.wait_for(_describe(page), timeout)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        return {'unreadable': type(error).__name__}


async def _describe(page):
    shown = {'place': page_place(getattr(page, 'url', None))}
    frames = []
    for frame in list(getattr(page, 'frames', None) or [])[1:MAX_FRAMES + 1]:
        place = page_place(getattr(frame, 'url', None))
        if place and place not in frames and not place.startswith('about:'):
            frames.append(place)
    if frames:
        shown['frames'] = frames
    labels = []
    for button in (await page.get_by_role('button').all())[:MAX_BUTTONS * 3]:
        try:
            if not await button.is_visible():
                continue
            label = await button.get_attribute('aria-label') or await button.inner_text()
        except Exception:
            continue
        label = button_label(label)
        if label and label not in labels:
            labels.append(label)
        if len(labels) >= MAX_BUTTONS:
            break
    shown['buttons'] = labels
    fields = 0
    for field in await page.locator('input:not([type=hidden]):not([type=checkbox]):not([type=radio])').all():
        try:
            fields += 1 if await field.is_visible() else 0
        except Exception:
            continue
    shown['textFields'] = fields
    return {key: value for key, value in shown.items() if value is not None}


async def page_says(page, *, timeout=READ_SECONDS):
    """The start of the text on the page, for the meeting's archive; '' when it cannot be read."""
    try:
        text = await asyncio.wait_for(page.locator('body').inner_text(), timeout)
    except asyncio.CancelledError:
        raise
    except Exception:
        return ''
    return scrub(' '.join(str(text or '').split()), SAYS_LIMIT) or ''


async def watch_join(page, state, note=None, *, every=JOIN_NOTE_SECONDS, sleep=asyncio.sleep):
    """Until cancelled (the browser got in, or gave up): every `every` seconds, note what the page
    shows on /health (state['joinPage']) and, through note(kind, **data), in the archive."""
    while True:
        await sleep(every)
        shown = await describe_page(page)
        state['joinPage'] = shown
        if note is not None:
            try:
                note('join_waiting', stage=state.get('stage'), page=shown, says=await page_says(page))
            except Exception:
                pass
