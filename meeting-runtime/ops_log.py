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
SEVERITY = {logging.DEBUG: 'DEBUG', logging.INFO: 'INFO', logging.WARNING: 'WARNING',
            logging.ERROR: 'ERROR', logging.CRITICAL: 'CRITICAL'}

# What scrub() takes out of text before it is logged.
_EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
# A link keeps its scheme and host. Its path and query (a meeting's id and passcode, a token) go.
_URL = re.compile(r'\b((?:https?|wss?)://[^/\s?#"\'<>]+)[^\s"\'<>]*', re.IGNORECASE)
# Phone numbers as people and providers write them: +15551234567, +1 (555) 123-4567,
# (555) 123-4567, 555-123-4567, and any run of 7 or more digits (a number without its +, a
# meeting id). Dates (2026-12-17) and times have shorter groups, and ids such as call-0123abcd are
# left alone: a run of digits inside a word or right after a hyphen is not taken.
_PHONE = re.compile(
    r'\+\d[\d\s().-]{5,}\d'
    r'|(?<![\w-])\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}(?![\w-])'
    r'|(?<![\w-])\d{7,}(?![\w-])')


def scrub(value, limit=TEXT_LIMIT):
    """Text safe to log: links cut to their host, email addresses and phone numbers replaced,
    whitespace folded into one line, at most `limit` characters. None stays None."""
    if value is None:
        return None
    text = ' '.join(str(value).split())
    text = _URL.sub(lambda match: match.group(1) + '/…', text)
    text = _EMAIL.sub('<email>', text)
    text = _PHONE.sub('<number>', text)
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
    logger.log(level, scrub(message, MESSAGE_LIMIT), exc_info=exc_info,
               extra={'smitline_fields': {
                   key: clean(value) for key, value in fields.items() if value is not None}})


def traceback_text(exc_info):
    """An exception's traceback, each line scrubbed like any other text (the exception's own
    message can carry a number or a link), at most TRACEBACK_LIMIT characters from its end, where
    the exception is."""
    lines = ''.join(traceback.format_exception(*exc_info)).rstrip().split('\n')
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
        message = record.getMessage()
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
    # aiohttp's access log would print every request with its query string (tokens): never.
    logging.getLogger('aiohttp.access').setLevel(logging.WARNING)
    return handler
