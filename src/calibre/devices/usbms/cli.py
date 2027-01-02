# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

import os
import shutil
import time
from io import UnsupportedOperation
from pathlib import Path
from typing import IO, TYPE_CHECKING

from calibre import fsync
from calibre.devices.errors import PathError
from calibre.utils import StreamOrPath
from calibre.utils.filenames import case_preserving_open_file, samefile

if TYPE_CHECKING:
    import builtins
    from collections.abc import Sequence


class File:
    def __init__(self, path: str) -> None:
        stats = os.stat(path)
        self.is_dir = os.path.isdir(path)
        self.is_readonly = not os.access(path, os.W_OK)
        self.ctime = getattr(stats, 'st_birthtime', stats.st_ctime)  # type: ignore
        self.wtime = stats.st_mtime
        self.size = stats.st_size
        if path.endswith(os.sep):
            path = path[:-1]
        self.path = path
        self.name = os.path.basename(path)


def check_transfer(infile: IO[bytes], dest: IO[bytes]) -> bool:
    infile.seek(0)
    dest.seek(0)
    return infile.read() == dest.read()


class CLI:
    _main_prefix: str | None = None
    _card_a_prefix: str | None = None
    _card_b_prefix: str | None = None
    SUPPORTS_SUB_DIRS: bool = False

    def delete_books(self, paths: Sequence[str], end_session: bool = True) -> None:
        raise NotImplementedError

    def get_file(self, path: str, outfile: IO[bytes], end_session: bool = True) -> None:
        path = self.munge_path(path)
        with open(path, 'rb') as src:
            shutil.copyfileobj(src, outfile)

    def put_file(self, infile: str | IO[bytes], path: str, replace_file: bool = False, end_session: bool = True) -> str:
        path = self.munge_path(path)
        # The case-preserving opener normalizes the path. Do not let file/..
        # or a directory link followed by .. select a different destination.
        target = Path(path)
        if os.pardir in target.parts:
            for part in (target, *target.parents):
                if part.name == os.pardir:
                    parent = part.parent
                    if not parent.is_dir() or parent.is_symlink() or parent.is_junction() or not samefile(str(part), os.path.normpath(part)):
                        raise PathError('Invalid destination: ' + path)
        with StreamOrPath(infile, 'rb') as infile:
            infile.seek(0)
            name = getattr(infile, 'name', None)
            src = os.fsdecode(name) if isinstance(name, (str, bytes, os.PathLike)) else ''
            if os.path.isdir(path):
                # An absolute source path would replace the device directory.
                if not src:
                    raise PathError('A destination filename is required for an unnamed stream')
                path = os.path.join(path, os.path.basename(src))
            # Open without truncating until we know what file the device path resolved to.
            try:
                dest, actual_path = case_preserving_open_file(path, 'ab' if replace_file else 'xb')
            except FileExistsError:
                raise PathError('File already exists: ' + path) from None
            with dest:
                if replace_file:
                    try:
                        same = os.path.sameopenfile(infile.fileno(), dest.fileno())
                    except AttributeError, UnsupportedOperation:
                        same = bool(src) and samefile(src, actual_path)
                    if same:
                        raise PathError('Source and destination are the same file: ' + path)
                    dest.seek(0)
                    dest.truncate()
                try:
                    shutil.copyfileobj(infile, dest)
                except OSError:
                    print('WARNING: First attempt to send file to device failed')
                    time.sleep(0.2)
                    infile.seek(0)
                    dest.seek(0)
                    dest.truncate()
                    shutil.copyfileobj(infile, dest)
                fsync(dest)
                # if not check_transfer(infile, dest): raise Exception('Transfer failed')
            return actual_path

    def munge_path(self, path: str) -> str:
        """
        Convert a device path of the form /path, carda:/path or cardb:/path into
        a filesystem path. Filesystem paths are returned unchanged. Raises
        PathError rather than returning a path that is not on the device because
        the storage card is absent or the path is relative.
        """
        for card, prefix in (('carda:', self._card_a_prefix), ('cardb:', self._card_b_prefix)):
            if path.startswith(card):
                if not prefix:
                    raise PathError('Storage card not present: ' + path)
                return prefix + path[len(card) :].lstrip('/')
        main = self._main_prefix or ''
        if main and path.startswith(main):
            return path
        if path.startswith('/'):
            if not ((self._card_a_prefix and path.startswith(self._card_a_prefix)) or (self._card_b_prefix and path.startswith(self._card_b_prefix))):
                path = main + path[1:] if main else path
        elif not os.path.isabs(path):
            raise PathError(f'Not a valid device path, it must start with /, carda:/ or cardb:/ : {path!r}')
        return path

    def list(self, path: str, recurse: bool = False, end_session: bool = True, munge: bool = True) -> builtins.list[tuple[str, builtins.list[File]]]:
        if munge:
            path = self.munge_path(path)
        if os.path.isfile(path):
            return [(os.path.dirname(path), [File(path)])]
        entries = [File(os.path.join(path, f)) for f in os.listdir(path)]
        dirs = [(path, entries)]
        for _file in entries:
            if recurse and _file.is_dir:
                dirs[len(dirs) :] = self.list(_file.path, recurse=True, munge=False)
        return dirs

    def mkdir(self, path: str, end_session: bool = True) -> None:
        if self.SUPPORTS_SUB_DIRS:
            path = self.munge_path(path)
            os.mkdir(path)

    def rm(self, path: str, end_session: bool = True) -> None:
        path = self.munge_path(path)
        self.delete_books([path])

    def touch(self, path: str, end_session: bool = True) -> None:
        path = self.munge_path(path)
        if not os.path.exists(path):
            open(path, 'wb').close()
        if not os.path.isdir(path):
            os.utime(path, None)
