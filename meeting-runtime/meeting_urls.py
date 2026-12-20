"""Pure URL recognition, shared by preflight and adapter registry."""
import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

INVITE_ERROR = 'Use a supported HTTPS Zoom, Teams, Google Meet, or Daily meeting invite.'
MEET_CODE = re.compile(r'^/[a-z]{3}-[a-z]{4}-[a-z]{3}/?$', re.I)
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
        if re.fullmatch(r'(?:[a-z0-9-]+\.)?zoom\.us', host) and ZOOM_PATH.fullmatch(url.path):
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
