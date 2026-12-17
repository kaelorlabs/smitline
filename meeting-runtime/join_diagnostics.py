"""What a meeting page shows while Smitline tries to get in: enough to tell why it never did.

A meeting machine is deleted after its meeting, and when the browser could not get in, nobody can
look at the page any more. So while the browser is not in the meeting yet, the bridge notes now and
then what the page is (describe_page) in the meeting's archive and on /health, and once more when
joining fails. Only the page's shape is kept: its host, its path with ids taken out, its title,
the labels of the buttons on it and how many text fields it has. A link's query (a passcode), the
meeting's id and anything that looks like a number or an email address stay out (ops_log.scrub).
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
LABEL_LIMIT = 40
TITLE_LIMIT = 80
# Path parts that are ids (digits, or long runs of letters and digits): a meeting's id, a token.
_ID_PART = re.compile(r'^(?=[^/]*\d)[A-Za-z0-9_-]{5,}$|^\d+$')


def page_place(url):
    """'host/path' of a page, its ids replaced with '…' and its query and fragment left out."""
    try:
        parts = urlsplit(str(url or ''))
    except ValueError:
        return None
    if not parts.hostname:
        return scrub(url, 60) if url else None
    path = '/'.join('…' if _ID_PART.match(part) else part for part in parts.path.split('/'))
    return scrub(f'{parts.hostname}{path}'.rstrip('/'), 120)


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
    try:
        shown['title'] = scrub(await page.title(), TITLE_LIMIT) or None
    except Exception:
        shown['title'] = None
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
        label = scrub(label, LABEL_LIMIT)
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


async def watch_join(page, state, note=None, *, every=JOIN_NOTE_SECONDS, sleep=asyncio.sleep):
    """Until cancelled (the browser got in, or gave up): every `every` seconds, note what the page
    shows on /health (state['joinPage']) and, through note(kind, **data), in the archive."""
    while True:
        await sleep(every)
        shown = await describe_page(page)
        state['joinPage'] = shown
        if note is not None:
            try:
                note('join_waiting', stage=state.get('stage'), page=shown)
            except Exception:
                pass
