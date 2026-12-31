"""Durable local storage for calls: one private directory per call."""
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import re
import secrets
import threading

from file_lock import file_lock
from schema_validation import reject_secrets


CALL_ID = re.compile(r'^call-[0-9a-f]{16}$')
STATUSES = (
    'queued', 'connecting', 'ringing', 'waiting', 'in_progress', 'summarizing',
    'completed', 'failed', 'canceled',
)
TERMINAL = frozenset({'completed', 'failed', 'canceled'})
END_REASONS = (
    'hangup', 'remote_hangup', 'no_answer', 'busy', 'voicemail', 'max_duration', 'hold_timeout',
    'canceled', 'meeting_ended', 'transferred', 'error',
)
RECORD_VERSION = 1


class CallNotFound(KeyError):
    pass


def _cut_short(path):
    """Whether a file's last line was cut short: it has text and does not end with a newline."""
    with open(path, 'rb') as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            return False
        handle.seek(-1, os.SEEK_END)
        return handle.read(1) != b'\n'


def new_call_id():
    return 'call-' + secrets.token_hex(8)


def require_call_id(value):
    if not isinstance(value, str) or not CALL_ID.fullmatch(value):
        raise CallNotFound(value)
    return value


def utcnow_iso(clock=None):
    moment = clock() if clock else datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def _atomic_write(path, body):
    tmp = path.with_name(f'.{path.name}.{secrets.token_hex(4)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, body.encode('utf-8'))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


class CallStore:
    """Snapshots in call.json, append-only events in events.jsonl.

    All writes happen on the daemon's event loop or under the store lock, so a
    call's snapshot and event sequence never interleave between writers.

    Every record read from the store carries `version`, which goes up with any change to the
    call: each write of call.json counts one (the stored `version`, 1 when created), and each
    event one (its sequence number, the events cursor). Both are on disk, so the version a
    reader saw stays below every later one, across restarts too. A transcript line is an
    event only, so following a call does not rewrite its record.
    """

    def __init__(self, root, *, clock=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.clock = clock
        self._lock = threading.RLock()
        self._sequences = {}  # call id -> (size of events.jsonl, its number of lines)
        self._owners = {}  # call id -> its owner, as list() last read them

    def now(self):
        return utcnow_iso(self.clock)

    def _dir(self, call_id):
        return self.root / require_call_id(call_id)

    def recording_path(self, call_id):
        """A call's own recording (call_recorder.py), next to its record."""
        return self._dir(call_id) / 'recording.wav'

    def create(self, record):
        call_id = require_call_id(record['id'])
        reject_secrets(record, 'call')
        with self._lock:
            directory = self._dir(call_id)
            directory.mkdir(mode=0o700)
            _atomic_write(directory / 'call.json', json.dumps(record, ensure_ascii=False, indent=2))
            (directory / 'events.jsonl').touch(mode=0o600)
            self._sequences[call_id] = (0, 0)
        return record

    def _shared(self, call_id):
        directory = self._dir(call_id)
        if not directory.is_dir():
            raise CallNotFound(call_id)
        return file_lock(directory / 'call.json')

    def _read(self, call_id):
        path = self._dir(call_id) / 'call.json'
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError as error:
            raise CallNotFound(call_id) from error

    def _stored_version(self, record):
        stored = record.get('version')
        return stored if isinstance(stored, int) and not isinstance(stored, bool) and stored > 0 else 1

    def get(self, call_id):
        record = self._read(call_id)
        record['version'] = self._stored_version(record) + self.sequence(call_id)
        return record

    def update(self, call_id, **changes):
        # The file lock is for the other call server of this data folder (servers.py).
        with self._lock, self._shared(call_id):
            record = self._read(call_id)
            record.update(changes)
            record['version'] = self._stored_version(record) + 1
            record['updatedAt'] = self.now()
            reject_secrets(record, 'call')
            _atomic_write(self._dir(call_id) / 'call.json',
                          json.dumps(record, ensure_ascii=False, indent=2))
            return dict(record, version=record['version'] + self.sequence(call_id))

    def list(self, *, owner=None, limit=20):
        """The calls, newest first: all of them, or one owner's.

        A call keeps the owner it was created with, so the store remembers it. The folder is
        looked at every time, so calls the other call server of this data folder (servers.py)
        adds, and calls deleted from it, are never missed. A record that cannot be read, such as
        one still being written, is tried again the next time.
        """
        known, owners, records = self._owners, {}, []
        for call_id in os.listdir(self.root):
            if call_id in known:
                owners[call_id] = known[call_id]
                if owner is not None and owners[call_id] != owner:
                    continue
            elif not CALL_ID.fullmatch(call_id):
                continue
            try:
                record = self.get(call_id)
            except (CallNotFound, ValueError):
                continue
            owners[call_id] = record.get('owner')
            if owner is not None and owners[call_id] != owner:
                continue
            records.append(record)
        self._owners = owners  # without the calls that are gone
        records.sort(key=lambda item: item.get('createdAt') or '', reverse=True)
        return records[:limit]

    def sequence(self, call_id):
        """The number of the call's last event (0 before any): the events cursor. Lines are
        counted, not parsed, so a line cut short (a daemon stopped mid-write) leaves the call
        readable."""
        path = self._dir(call_id) / 'events.jsonl'
        try:
            # The file's size says whether the other call server (servers.py) added any since.
            size = path.stat().st_size
            known = self._sequences.get(call_id)
            if known is None or known[0] != size:
                raw = path.read_bytes()
                known = len(raw), sum(1 for line in raw.decode('utf-8', 'replace').splitlines()
                                      if line.strip())
                self._sequences[call_id] = known
        except FileNotFoundError as error:
            raise CallNotFound(call_id) from error
        return known[1]

    def append_event(self, call_id, event_type, **data):
        reject_secrets(data, 'call event')
        with self._lock, self._shared(call_id):
            path = self._dir(call_id) / 'events.jsonl'
            if not path.exists():
                raise CallNotFound(call_id)
            number = self.sequence(call_id) + 1
            event = {
                'id': str(number),
                'type': event_type,
                'at': self.now(),
                'callId': call_id,
                'data': data,
            }
            # After a line cut short (a daemon stopped mid-write), start a new line: joined to the
            # cut one, this event would be lost with it.
            start = '\n' if _cut_short(path) else ''
            with open(path, 'a', encoding='utf-8') as handle:
                handle.write(start + json.dumps(event, ensure_ascii=False) + '\n')
                handle.flush()
                self._sequences[call_id] = (os.fstat(handle.fileno()).st_size, number)
            return event

    def events(self, call_id, *, after=None):
        path = self._dir(call_id) / 'events.jsonl'
        try:
            lines = path.read_text(encoding='utf-8').splitlines()
        except FileNotFoundError as error:
            raise CallNotFound(call_id) from error
        events = []
        for line in lines:
            try:
                event = json.loads(line) if line.strip() else None
            except ValueError:
                continue    # a line cut short: its number stays taken (sequence counts lines)
            if isinstance(event, dict) and 'id' in event:
                events.append(event)
        if after is None:
            return events
        try:
            after_number = int(after)
        except (TypeError, ValueError):
            return events
        return [event for event in events if int(event['id']) > after_number]

    def append_usage(self, entry):
        reject_secrets(entry, 'usage')
        with self._lock:
            path = self.root / 'usage.jsonl'
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, (json.dumps(entry, ensure_ascii=False) + '\n').encode('utf-8'))
            finally:
                os.close(fd)
