"""Pure URL recognition, shared by preflight and adapter registry."""
import re
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

INVITE_ERROR = 'Use a supported HTTPS Zoom, Teams, Google Meet, or Daily meeting invite.'
MEET_CODE = re.compile(r'^/[a-z]{3}-[a-z]{4}-[a-z]{3}/?$', re.I)
# Zoom's own site, or an account's: us05web.zoom.us, acme.zoom.us.
ZOOM_HOST = re.compile(r'(?:[a-z0-9-]{1,63}\.)?zoom\.us')
# A Zoom invite (/j/<id>), or the address of its web client, which people copy from the browser.
ZOOM_PATH = re.compile(r'/(?:j/|wc/(?:join/)?)([0-9]+)(?:/(?:join|start))?/?')
# Zoom's own passcodes are at most 10 characters; the one in an invite link (pwd=) is a longer code.
ZOOM_PASSCODE_MAX = 10
# A Daily room: https://<the account's subdomain>.daily.co/<room name>. Daily's own sites on
# daily.co (www, docs, the dashboard) are not rooms.
DAILY_HOST = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.daily\.co')
DAILY_ROOM = re.compile(r'/[A-Za-z0-9_-]{1,128}/?')
DAILY_SITES = frozenset({'www', 'api', 'docs', 'dashboard', 'help', 'status', 'blog',
                         'reference-python', 'reference-js'})

def platform_for_url(value):
    try:
        url = urlsplit(value)
        if url.scheme != 'https' or url.username or url.password or url.port not in (None, 443):
            raise ValueError()
        host = url.hostname or ''
        if ZOOM_HOST.fullmatch(host) and ZOOM_PATH.fullmatch(url.path):
            return 'zoom'
        if host in ('teams.microsoft.com', 'teams.live.com') and re.match(r'^/(?:l/meetup-join/[^/]+|meet/[^/]+)', url.path):
            return 'teams'
        if host == 'meet.google.com' and MEET_CODE.fullmatch(url.path):
            return 'meet'
        if (DAILY_HOST.fullmatch(host) and host.split('.')[0] not in DAILY_SITES
                and DAILY_ROOM.fullmatch(url.path)):
            return 'daily'
    except (ValueError, TypeError):
        pass
    raise ValueError(INVITE_ERROR)

def meeting_name(value):
    """The meeting an invite link is for, as (platform, its id): the same for every link to it,
    whatever passcode, tracking or account parameters a link carries."""
    platform = platform_for_url(value)
    url = urlsplit(value)
    path = [unquote(part) for part in url.path.split('/') if part]
    if platform == 'zoom':
        return platform, ZOOM_PATH.fullmatch(url.path)[1]  # its number, in an invite or the web client's address
    if platform == 'teams':
        if path[0] == 'meet':
            return platform, path[1]
        # /l/meetup-join/<chat>/<message>: meetings in one channel share the chat and differ in the
        # message; a meeting with a chat of its own has 0 there.
        return platform, path[2], path[3] if len(path) > 3 else '0'
    if platform == 'meet':
        return platform, path[0].lower()
    return platform, url.hostname, path[0]

def normalize_url(value):
    platform = platform_for_url(value)
    url = urlsplit(value)
    path = f'/wc/join/{ZOOM_PATH.fullmatch(url.path)[1]}' if platform == 'zoom' else url.path
    return urlunsplit((url.scheme, url.netloc, path, url.query, ''))

def zoom_link_passcode(value):
    """What a Zoom link carries as its passcode (pwd=): usually Zoom's long code for it, or the
    passcode itself, added by someone who only had that. '' without one."""
    try:
        return (parse_qs(urlsplit(value).query).get('pwd') or [''])[0].strip()
    except ValueError:
        return ''

def zoom_passcode(value):
    """The passcode to type into Zoom's form, when the link carries it as people write it."""
    passcode = zoom_link_passcode(value)
    return passcode if len(passcode) <= ZOOM_PASSCODE_MAX else ''
