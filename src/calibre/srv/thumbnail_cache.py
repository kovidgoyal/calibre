#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
A disk cache of cover thumbnails for the Content server that is kept across
server restarts.

Entries are named by a hash of everything their contents depend on, so an
entry never has to be invalidated, once its inputs change it is no longer used
and is eventually pruned. Entries are written to a temporary file that is then
atomically renamed into place, so readers, including other server processes
sharing the cache, such as the server embedded in the calibre GUI, never see a
partially written entry, even if a server is killed while writing one.
"""

import hashlib
import os
import sys
import tempfile
import time
import traceback
from contextlib import suppress
from threading import Lock, Thread
from typing import IO, TYPE_CHECKING

from calibre.utils.filenames import atomic_rename
from calibre.utils.shared_file import share_open

if TYPE_CHECKING:
    from collections.abc import Callable

MAX_SIZE = 256 * 1024 * 1024
# The cache is pruned to this fraction of MAX_SIZE, so it is not pruned again
# after every write once it is full
PRUNE_TO = 0.8
# The mtime of an entry is the time it was last used, for pruning the least
# recently used entries. Update it at most this often to avoid a write for
# every use.
TOUCH_INTERVAL = 24 * 60 * 60
# Temporary files older than this were left behind by a server that was killed
# while writing them
STALE_TEMP_FILE_AGE = 60 * 60
TEMP_FILE_PREFIX = '_'
# How long to wait before trying to use a cache location that failed again
RETRY_INTERVAL = 10 * 60
# Entries are JPEG images, which end with this marker. An entry without it is
# truncated, for example by a power loss before it was flushed to disk.
JPEG_END_MARKER = b'\xff\xd9'
CacheKey = tuple[str | int | float | bool, ...]


def log_to_stderr(*args: object) -> None:
    print(*args, file=sys.stderr)


class ThumbnailDiskCache:
    def __init__(self, location: str, max_size: int = MAX_SIZE, log: Callable[..., object] = log_to_stderr, auto_prune: bool = True) -> None:
        self.location = location
        self.max_size = max_size
        self.log = log
        self.auto_prune = auto_prune
        self.lock = Lock()
        self.written_since_prune = 0
        # Other processes may have filled the cache, so prune once at startup
        self.pruned_once = False
        self.pruning = False
        self.disabled_until = 0.0

    @property
    def usable(self) -> bool:
        return time.monotonic() >= self.disabled_until

    def path_for(self, key: CacheKey) -> str:
        h = hashlib.sha256(repr(key).encode('utf-8')).hexdigest()
        return os.path.join(self.location, h[:2], h[2:] + '.jpg')

    def get(self, path: str) -> IO[bytes] | None:
        try:
            ans = share_open(path, 'rb')
        except FileNotFoundError, NotADirectoryError, PermissionError:
            # PermissionError is how Windows reports an entry pending deletion
            # by another process pruning the cache
            return None
        except OSError as err:
            self.log(f'Failed to read the cached thumbnail {path} with error: {err}')
            return None
        try:
            st = os.fstat(ans.fileno())
            if st.st_size >= len(JPEG_END_MARKER):
                ans.seek(-len(JPEG_END_MARKER), os.SEEK_END)
                complete = ans.read() == JPEG_END_MARKER
                ans.seek(0)
            else:
                complete = False
        except OSError as err:
            ans.close()
            self.log(f'Failed to read the cached thumbnail {path} with error: {err}')
            return None
        if not complete:
            ans.close()
            self.remove(path)
            return None
        if time.time() - st.st_mtime > TOUCH_INTERVAL:
            try:
                os.utime(path)
            except FileNotFoundError:
                pass  # pruned by another process after it was opened
            except OSError as err:
                # Not fatal, the entry is just more likely to be pruned
                self.log(f'Failed to mark the cached thumbnail {path} as used with error: {err}')
        return ans

    def put(self, path: str, data: bytes) -> IO[bytes] | None:
        """Store data at path and return it opened for reading, or None if it
        could not be stored."""
        dirpath = os.path.dirname(path)
        try:
            os.makedirs(dirpath, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(dir=dirpath, prefix=TEMP_FILE_PREFIX, suffix='.tmp')
        except OSError as err:
            self.disable(err)
            return None
        try:
            with open(fd, 'wb') as f:
                f.write(data)
            atomic_rename(temp_path, path)
        except BaseException as err:
            with suppress(FileNotFoundError):
                os.remove(temp_path)
            if not isinstance(err, OSError):
                raise
            self.log(f'Failed to write the cached thumbnail {path} with error: {err}')
            return None
        self.data_written(len(data))
        try:
            return share_open(path, 'rb')
        except FileNotFoundError, PermissionError:
            return None  # pruned by another process since it was written

    def disable(self, err: OSError) -> None:
        # The location cannot be used, so do not try again for a while,
        # rather than failing for every thumbnail
        with self.lock:
            if not self.usable:
                return
            self.disabled_until = time.monotonic() + RETRY_INTERVAL
        self.log(f'Failed to use the thumbnail cache at {self.location}, thumbnails will not be kept across restarts. Error: {err}')

    def data_written(self, size: int) -> None:
        with self.lock:
            self.written_since_prune += size
            if not self.auto_prune or self.pruning or (self.pruned_once and self.written_since_prune < self.max_size * (1 - PRUNE_TO)):
                return
            self.pruning = self.pruned_once = True
            self.written_since_prune = 0
        try:
            Thread(target=self.prune_in_thread, name='PruneThumbnailCache', daemon=True).start()
        except RuntimeError as err:
            with self.lock:
                self.pruning = False
            self.log(f'Failed to start pruning the thumbnail cache with error: {err}')

    def prune_in_thread(self) -> None:
        try:
            self.prune()
        except Exception:
            self.log('Failed to prune the thumbnail cache:', traceback.format_exc())
        finally:
            with self.lock:
                self.pruning = False

    def remove(self, path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass  # removed by another process pruning the cache
        except OSError as err:
            self.log(f'Failed to remove the cached thumbnail {path} with error: {err}')

    def prune(self, now: float | None = None) -> None:
        "Remove the least recently used entries if the cache is too large"
        now = time.time() if now is None else now
        entries: list[tuple[float, int, str]] = []
        total = 0
        for dirpath, _, filenames in os.walk(self.location):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path)
                except FileNotFoundError:
                    continue
                if name.startswith(TEMP_FILE_PREFIX):
                    if now - st.st_mtime > STALE_TEMP_FILE_AGE:
                        self.remove(path)
                    continue
                entries.append((st.st_mtime, st.st_size, path))
                total += st.st_size
        if total <= self.max_size:
            return
        entries.sort()
        target = self.max_size * PRUNE_TO
        for _, size, path in entries:
            if total <= target:
                break
            self.remove(path)
            total -= size
