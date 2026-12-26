"""Two call servers on one data folder, so a new version can start while the old one finishes its calls.

A daemon with a name (SMITLINE_SERVER_NAME, such as `blue`) keeps, in .smitline/servers:

- <name>.lock, locked for as long as it runs. The system lets go of the lock however the daemon
  ends, so a lock nobody holds means that server is gone and its calls may be closed;
- <name>.json, where the other server reaches it, and <name>.auth, its token for that;
- <name>.calls/<call id>, one for each call or meeting it is running, with the call's owner.

The rules, with another named server running:

- a call belongs to the server running it. The other neither closes it nor adopts its meeting, and
  passes on whatever an app asks about it (server_relay.py), so an app keeps one address;
- limits count both servers' calls and meetings;
- one unfinished call to a number for each owner, whichever server has it.

Without a name nothing here applies: one daemon, as ever. Both servers must run on one computer: the
locks are the operating system's.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import asyncio
import hashlib
import json
import os
import re

from call_store import CALL_ID
from file_lock import fcntl, open_lock
from runtime_state import write_private_file

NAME = re.compile(r'^[a-z][a-z0-9-]{0,30}$')
# How often a start waiting for the other server's start of the same owner looks again.
START_POLL = 0.1


class ServerRunning(RuntimeError):
    """Another daemon already runs under this name."""


def server_name(environ):
    """SMITLINE_SERVER_NAME, or None for the only daemon of an installation."""
    name = str(environ.get('SMITLINE_SERVER_NAME') or '').strip()
    if not name:
        return None
    if not NAME.fullmatch(name):
        raise ValueError('SMITLINE_SERVER_NAME takes small letters, digits and dashes, such as blue')
    if fcntl is None:
        raise ValueError('SMITLINE_SERVER_NAME needs Linux or macOS')
    return name


def _try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


class Servers:
    """This daemon's place among the servers of one data folder. `name` None: the only one."""

    def __init__(self, folder, name=None):
        self.folder = Path(folder)
        self.name = name
        self._lock_fd = None
        if name is None:
            return
        self.folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        (self.folder / 'starts').mkdir(mode=0o700, exist_ok=True)
        fd = open_lock(self.folder / f'{name}.lock')
        if not _try_lock(fd):
            os.close(fd)
            raise ServerRunning(f'a call server named {name} is already running')
        self._lock_fd = fd
        # What the last server of this name was running ended with it.
        for path in self._calls_folder(name).glob('call-*'):
            path.unlink(missing_ok=True)
        self._calls_folder(name).mkdir(mode=0o700, exist_ok=True)

    def _calls_folder(self, name):
        return self.folder / f'{name}.calls'

    @property
    def token_path(self):
        return self.folder / f'{self.name}.auth'

    def announce(self, host, port):
        """Where the other server reaches this one."""
        if self.name is not None:
            write_private_file(self.folder / f'{self.name}.json', json.dumps({
                'url': f'http://{f"[{host}]" if ":" in host else host}:{port}',
                'startedAt': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            }) + '\n')

    def close(self):
        """Stop being a server: what it still held is anyone's to close."""
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    # The other servers -----------------------------------------------------------------------------

    def running(self, name):
        """Whether the server `name` runs: it holds its lock."""
        try:
            fd = os.open(self.folder / f'{name}.lock', os.O_RDWR | getattr(os, 'O_CLOEXEC', 0))
        except FileNotFoundError:
            return False
        try:
            return not _try_lock(fd)
        finally:
            os.close(fd)

    def others(self):
        """The names of the other servers running now."""
        if self.name is None:
            return []
        return sorted(path.stem for path in self.folder.glob('*.lock')
                      if path.stem != self.name and NAME.fullmatch(path.stem) and self.running(path.stem))

    def is_elsewhere(self, name):
        """Whether `name` (from a meeting's claim, say) is another server that runs."""
        return bool(name) and self.name is not None and name != self.name \
            and bool(NAME.fullmatch(str(name))) and self.running(name)

    def holder(self, call_id):
        """The other server running this call, or None: this one has it, or it has ended."""
        if self.name is None or not CALL_ID.fullmatch(str(call_id or '')):
            return None
        for folder in self.folder.glob('*.calls'):
            name = folder.name[:-len('.calls')]
            if name != self.name and (folder / call_id).exists() and self.running(name):
                return name
        return None

    def elsewhere(self, owner=None):
        """The ids of the calls the other servers run, of one owner when given."""
        found = []
        for name in self.others():
            for path in self._calls_folder(name).glob('call-*'):
                if not CALL_ID.fullmatch(path.name):
                    continue    # being written
                if owner is not None:
                    try:
                        if path.read_text(encoding='utf-8') != owner:
                            continue
                    except OSError:
                        continue    # it ended meanwhile
                found.append(path.name)
        return found

    def address(self, name):
        """(url, token) of another server; None when it has not said yet."""
        try:
            url = json.loads((self.folder / f'{name}.json').read_text(encoding='utf-8'))['url']
            token = (self.folder / f'{name}.auth').read_text(encoding='utf-8').strip()
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return url, token

    # This server's calls ---------------------------------------------------------------------------

    def hold(self, call_id, owner):
        if self.name is not None:
            write_private_file(self._calls_folder(self.name) / call_id, owner)

    def release(self, call_id):
        if self.name is not None:
            (self._calls_folder(self.name) / call_id).unlink(missing_ok=True)

    @contextmanager
    def _start_lock(self, owner):
        name = hashlib.sha256(str(owner).encode('utf-8')).hexdigest()[:32]
        fd = open_lock(self.folder / 'starts' / name)
        try:
            yield fd
        finally:
            os.close(fd)

    async def start_turn(self, owner, patience):
        """A turn at starting calls for `owner`, so the same request sent to both servers at once
        dials once. Returns what gives the turn back; None when `patience` seconds were not enough."""
        if self.name is None:
            return lambda: None
        manager = self._start_lock(owner)
        fd = manager.__enter__()
        deadline = asyncio.get_running_loop().time() + patience
        try:
            while not _try_lock(fd):
                if asyncio.get_running_loop().time() >= deadline:
                    manager.__exit__(None, None, None)
                    return None
                await asyncio.sleep(START_POLL)
        except BaseException:
            manager.__exit__(None, None, None)
            raise
        return lambda: manager.__exit__(None, None, None)


class OpenCalls(dict):
    """call id -> context of the calls this daemon runs, each held for the other server to see."""

    def __init__(self, servers):
        super().__init__()
        self._servers = servers

    def __setitem__(self, call_id, context):
        self._servers.hold(call_id, context.owner)
        super().__setitem__(call_id, context)

    def pop(self, call_id, *default):
        self._servers.release(call_id)
        return super().pop(call_id, *default)

    def clear(self):
        for call_id in list(self):
            self.pop(call_id)
