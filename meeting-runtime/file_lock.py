"""A file held against another process that reads, changes and saves it too: two call servers may
share one data folder (servers.py)."""
from contextlib import contextmanager
from pathlib import Path
import os

try:
    import fcntl
except ImportError:  # Windows has no flock; one daemon there never needs it
    fcntl = None


def open_lock(path):
    return os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_CLOEXEC', 0), 0o600)


@contextmanager
def file_lock(path):
    """Hold a file against another process that reads, changes and saves it too, by locking its folder
    (no file of its own to leave behind). Held for one small save at a time, so waiting for it is
    waiting for that save; never for a second file of the folder meanwhile."""
    if fcntl is None:
        yield
        return
    folder = Path(path).parent
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)
