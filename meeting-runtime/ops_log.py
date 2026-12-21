"""Operational log lines: what happened to calls and meetings, never what was said or who was called.

The daemon keeps no other log, so when a call fails or a meeting never gets in, these lines are how
an operator finds out why. Each line names the call or meeting by its id and says what went wrong in
Smitline's terms. Phone numbers, email addresses, meeting links and anything said on a call stay out
(scrub()). A hosted deployment sets SMITLINE_LOG_FORMAT=json and gets one JSON object per line, with
the `severity` and `message` fields Google Cloud Logging reads. The default is a plain line for
people reading `docker logs`.
"""
import json
import logging
import os
import re
import sys
import traceback
from datetime import datetime, timezone


LOG_FORMATS = ('text', 'json')
LOG_LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR')
# The longest text a line keeps of an error or a field: enough to tell one failure from another.
TEXT_LIMIT = 300
MESSAGE_LIMIT = 500
TRACEBACK_LIMIT = 8000
# How much of a text is read at all: a message can repeat what a client sent, up to a whole request,
# and cleaning runs on the event loop that carries every call's sound.
READ_LIMIT = 4000
SEVERITY = {logging.DEBUG: 'DEBUG', logging.INFO: 'INFO', logging.WARNING: 'WARNING',
            logging.ERROR: 'ERROR', logging.CRITICAL: 'CRITICAL'}

# What scrub() takes out of text before it is logged.
# Each pattern takes time in step with the text's length, whatever the text: what comes before an @ or
# a :// is bounded, so a long run without one is not read again from each of its characters.
_EMAIL = re.compile(r'[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+')
# A link keeps its scheme and host. Its path and query (a meeting's id and passcode, a token) go.
_URL = re.compile(r'\b([a-z][a-z0-9+.-]{0,30})://(?:[^/\s?#"\'<>@]*@)?([^/\s?#"\'<>]+)[^\s"\'<>]*', re.IGNORECASE)
# A link written without its scheme (zoom.us/j/81234567890?pwd=…) keeps its host.
_BARE_URL = re.compile(r'(?<![\w@./-])((?:[a-z0-9-]+\.)+[a-z]{2,24})/[^\s"\'<>]*', re.IGNORECASE)
# Keys and tokens: a bearer token, keys by their prefixes (OpenAI, Stripe, Smitline's own), and any
# run of 40 or more letters and digits. Stripe's object ids (cs_live_…, pi_…) are not keys and stay:
# they are how a payment is found.
_SECRET = re.compile(
    r'(?i:\bbearer\s+\S+)'
    r'|\b(?:sk|rk|pk|whsec|smo_at|smo_rt|smk)[_-][A-Za-z0-9_-]{8,}'
    r'|(?<![\w+-])(?!(?:cs|pi|ch|cus|evt|in|txn|re|seti|pm|sub|acct|po|tr|il|ii|price|prod)_)'
    r'[A-Za-z0-9_+-]{40,}')
# Phone numbers however they are written: digits with spaces, dots, dashes or parentheses between
# them, with or without a +: +1 (415) 555-0142, 1-415-555-0142, (415)555-0142, 020 7946 0958,
# 06 12 34 56 78. A run with 7 digits or more is taken, unless it is an IP address, and without the
# dates it starts with; one right after a letter, a digit, a hyphen, a dot or a colon
# (call-0123456789abcdef, a time) is not.
_PHONE_RUN = re.compile(r'(?<![\w.:-])[+(]?\d[\d\s().-]*')
_DATES = re.compile(r'[+(]?(?:\d{4}-\d{2}-\d{2}\b[\s().-]*)+')
_IP_ADDRESS = re.compile(r'\d{1,3}(?:\.\d{1,3}){3}')


def _phone(match):
    run, after = match.group(0), match.string[match.end():match.end() + 1]
    # The number ends at the run's last digit that no letter, digit, underscore or hyphen follows.
    end = len(run)
    while end and not (run[end - 1].isdigit() and not re.match(r'[\w-]', run[end:end + 1] or after)):
        end -= 1
    dates = _DATES.match(run, 0, end)
    start = dates.end() if dates else 0
    number = run[start:end]
    if sum(char.isdigit() for char in number) < 7 or _IP_ADDRESS.fullmatch(number.lstrip('+(')):
        return run
    return run[:start] + '<number>' + run[end:]


def scrub(value, limit=TEXT_LIMIT):
    """Text safe to log: links cut to their host, keys, email addresses and phone numbers
    replaced, whitespace folded into one line, at most `limit` characters. None stays None. Only
    the start of a very long text is read (READ_LIMIT), up to its last whole word."""
    if value is None:
        return None
    text = str(value)
    if len(text) > READ_LIMIT:
        text = text[:READ_LIMIT].rpartition(' ')[0] or text[:READ_LIMIT]
    text = ' '.join(text.split())
    text = _URL.sub(lambda match: f'{match.group(1)}://{match.group(2)}/…', text)
    text = _SECRET.sub('[redacted]', text)
    text = _EMAIL.sub('<email>', text)
    text = _BARE_URL.sub(lambda match: match.group(1) + '/…', text)
    text = _PHONE_RUN.sub(_phone, text)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def clean(value, depth=0):
    """A field's value made safe to log: text scrubbed, numbers and booleans as they are, short
    lists and mappings cleaned the same way (three levels deep, twenty items each)."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth < 3 and isinstance(value, dict):
        return {str(key)[:40]: clean(item, depth + 1) for key, item in list(value.items())[:20]}
    if depth < 3 and isinstance(value, (list, tuple)):
        return [clean(item, depth + 1) for item in list(value)[:20]]
    return scrub(value)


def event(logger, level, message, *, exc_info=None, **fields):
    """Log `message` with its fields (the call's id, a code, ...), each made safe to log. Fields
    that are None are left out. exc_info=True adds the exception being handled, with its
    traceback (formatted by the formatters below, which scrub it too)."""
    if not logger.isEnabledFor(level):
        return
    # stacklevel: the line names the function that called event(), not event() itself.
    logger.log(level, scrub(message, MESSAGE_LIMIT), exc_info=exc_info, stacklevel=2,
               extra={'smitline_fields': {
                   key: clean(value) for key, value in fields.items() if value is not None}})


def traceback_text(exc_info):
    """An exception's traceback, each line scrubbed like any other text (the exception's own
    message can carry a number or a link), at most TRACEBACK_LIMIT characters from its end, where
    the exception is."""
    text = ''.join(traceback.format_exception(*exc_info)).rstrip()
    lines = text[-4 * TRACEBACK_LIMIT:].split('\n')
    if len(text) > 4 * TRACEBACK_LIMIT:
        lines[0] = '…'  # cut somewhere: what is left of it may be half a number
    text = '\n'.join(line[:len(line) - len(line.lstrip())] + scrub(line, MESSAGE_LIMIT)
                     if line.strip() else '' for line in lines)
    return text if len(text) <= TRACEBACK_LIMIT else '…' + text[-(TRACEBACK_LIMIT - 1):]


def fields_of(record):
    """The fields event() gave a log record ({} for any other record)."""
    fields = getattr(record, 'smitline_fields', None)
    return dict(fields) if isinstance(fields, dict) else {}


class JsonFormatter(logging.Formatter):
    """One JSON object per line, as Google Cloud Logging reads it: `severity`, `message`, the time,
    the logger's name and the line's fields. An exception's traceback goes into `message` itself,
    which is where Error Reporting looks for one."""

    def format(self, record):
        # Libraries' lines too (asyncio's "Task exception was never retrieved", aiohttp's errors)
        # can carry a number or a link: every message is scrubbed here, not only event()'s.
        message = scrub(record.getMessage(), MESSAGE_LIMIT)
        if record.exc_info:
            message = f'{message}\n{traceback_text(record.exc_info)}'
        payload = {
            'severity': SEVERITY.get(record.levelno, 'DEFAULT'),
            'message': message,
            'time': datetime.fromtimestamp(record.created, timezone.utc).isoformat().replace('+00:00', 'Z'),
            'logger': record.name,
        }
        for key, value in fields_of(record).items():
            payload.setdefault(key, value)
        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """time LEVEL logger: message key=value ..., the traceback (if any) on the lines after."""

    def __init__(self):
        super().__init__('%(asctime)s %(levelname)s %(name)s: %(message)s')

    def formatException(self, exc_info):
        return traceback_text(exc_info)

    def format(self, record):
        # A copy whose message is scrubbed (the record itself goes on to other handlers as it is).
        record = logging.makeLogRecord({**record.__dict__, 'msg': scrub(record.getMessage(), MESSAGE_LIMIT),
                                        'args': None})
        line = super().format(record)
        fields = fields_of(record)
        if fields:
            extra = ' '.join(f'{key}={json.dumps(value, ensure_ascii=False, default=str)}'
                             for key, value in fields.items())
            head, newline, rest = line.partition('\n')
            line = f'{head} {extra}{newline}{rest}'
        return line


def log_format(environ):
    chosen = str(environ.get('SMITLINE_LOG_FORMAT') or '').strip().lower()
    return chosen if chosen in LOG_FORMATS else 'text'


def configure(environ=None, stream=None):
    """Send the daemon's log lines (Smitline's own, and its libraries' warnings such as an aiohttp
    handler's traceback) to stdout in SMITLINE_LOG_FORMAT, at SMITLINE_LOG_LEVEL (default INFO).
    Returns the handler it installed. A second call replaces it rather than doubling every line."""
    environ = os.environ if environ is None else environ
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, 'smitline_ops', False):
            root.removeHandler(handler)
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.smitline_ops = True
    handler.setFormatter(JsonFormatter() if log_format(environ) == 'json' else TextFormatter())
    root.addHandler(handler)
    level = str(environ.get('SMITLINE_LOG_LEVEL') or 'INFO').strip().upper()
    root.setLevel(level if level in LOG_LEVELS else 'INFO')
    # aiohttp's access log would print every request with its query string (tokens): never. The
    # HTTP clients print every request they make at INFO: their warnings are enough.
    for noisy in ('aiohttp.access', 'httpx', 'httpcore', 'openai', 'urllib3', 'websockets'):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return handler
