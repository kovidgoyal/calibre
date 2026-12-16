#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import hashlib
import io
import json
import ntpath
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
import time
import uuid
from collections import Counter
from functools import partial
from pathlib import PureWindowsPath
from typing import IO, TYPE_CHECKING, NamedTuple, Self, Unpack

from calibre import prints
from calibre.constants import CONFIG_DIR_MODE, config_dir, filesystem_encoding, ismacos, iswindows
from calibre.utils.config import JSONConfig
from calibre.utils.config_base import StringConfig, create_global_prefs, prefs
from calibre.utils.filenames import retry_on_fail, samefile
from calibre.utils.localization import _
from polyglot.binary import as_hex_unicode
from polyglot.builtins import error_message

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from threading import Event

    from calibre.db.cache import Cache
    from calibre.prints import PrintKwargs

    type ProgressCallback = Callable[[str, int, int], object]

# Export {{{


class FileDest:
    def __init__(self, key: str, exporter: Exporter, mtime: float | None = None) -> None:
        self.exporter, self.key = exporter, key
        self.hasher = hashlib.sha1()
        self.start_part_number, self.start_pos = exporter.current_pos()
        self._discard = False
        self.mtime = mtime
        self.size = 0

    def discard(self) -> None:
        self._discard = True

    def write(self, data: bytes) -> None:
        self.size += len(data)
        written = self.exporter.write(data)
        if len(data) != written:
            raise RuntimeError(f'Exporter failed to write all data: {len(data)} != {written}')
        self.hasher.update(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        if not self._discard:
            digest = str(self.hasher.hexdigest())
            self.exporter.file_metadata[self.key] = (
                self.start_part_number,
                self.start_pos,
                self.size,
                digest,
                self.mtime,
            )
        del self.exporter, self.hasher

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class Exporter:
    VERSION = 1
    TAIL_FMT = b'!II?'  # part_num, version, is_last
    MDATA_SZ_FMT = b'!Q'
    EXT = '.calibre-data'

    @classmethod
    def tail_size(cls) -> int:
        return struct.calcsize(cls.TAIL_FMT)

    def __init__(self, path_to_export_dir: str, part_size: int | None = None) -> None:
        # default part_size is 1 GB
        self.part_size = (1 << 30) if part_size is None else part_size
        self.base = os.path.abspath(path_to_export_dir)
        self.commited_parts = []
        self.current_part = None
        self.file_metadata = {}
        self.tail_sz = self.tail_size()
        self.metadata: dict[str, object] = {'file_metadata': self.file_metadata}

    def set_metadata(self, key: str, val: object) -> None:
        if key in self.metadata:
            raise KeyError(f'The metadata already contains the key: {key}')
        self.metadata[key] = val

    def current_pos(self) -> tuple[int, int]:
        pos = 0
        if self.current_part is not None:
            pos = self.current_part.tell()
            if pos >= self.part_size - self.tail_sz:
                self.new_part()
                pos = 0
        return len(self.commited_parts) + 1, pos

    def write(self, data: bytes) -> int:
        written = 0
        mv = memoryview(data)
        while len(mv) > 0:
            if self.current_part is None:
                self.new_part()
            assert self.current_part is not None
            max_size = self.part_size - self.tail_sz - self.current_part.tell()
            if max_size <= 0:
                self.new_part()
                assert self.current_part is not None
                max_size = self.part_size - self.tail_sz
            chunk = mv[:max_size]
            w = self.current_part.write(chunk)
            mv = mv[w:]
            written += w
        return written

    def new_part(self) -> None:
        self.commit_part()
        self.current_part = open(os.path.join(self.base, f'part-{len(self.commited_parts) + 1:04d}{self.EXT}'), 'wb')  # ruff: ignore[open-file-without-context-manager]

    def commit_part(self, is_last: bool = False) -> None:
        if self.current_part is not None:
            self.current_part.write(struct.pack(self.TAIL_FMT, len(self.commited_parts) + 1, self.VERSION, is_last))
            self.current_part.close()
            self.commited_parts.append(self.current_part.name)
            self.current_part = None

    def commit(self) -> None:
        raw = json.dumps(self.metadata, ensure_ascii=False)
        if not isinstance(raw, bytes):
            raw = raw.encode('utf-8')
        self.new_part()
        orig, self.part_size = self.part_size, sys.maxsize
        self.write(raw)
        self.write(struct.pack(self.MDATA_SZ_FMT, len(raw)))
        self.part_size = orig
        self.commit_part(is_last=True)

    def add_file(self, fileobj: IO[bytes], key: str) -> None:
        try:
            mtime = os.fstat(fileobj.fileno()).st_mtime
        except io.UnsupportedOperation, OSError:
            mtime = None
        with self.start_file(key, mtime=mtime) as dest:
            shutil.copyfileobj(fileobj, dest)

    def start_file(self, key: str, mtime: float | None = None) -> FileDest:
        return FileDest(key, self, mtime=mtime)

    def export_dir(self, path: str, dir_key: str) -> None:
        pkey = as_hex_unicode(dir_key)
        self.metadata[dir_key] = files = []
        for dirpath, dirnames, filenames in os.walk(path):
            for fname in filenames:
                fpath = os.path.join(dirpath, fname)
                rpath = os.path.relpath(fpath, path).replace(os.sep, '/')
                key = f'{pkey}:{rpath}'
                try:
                    with open(fpath, 'rb') as f:
                        self.add_file(f, key)
                except OSError:
                    if not iswindows:
                        raise
                    time.sleep(1)
                    with open(fpath, 'rb') as f:
                        self.add_file(f, key)
                files.append((key, rpath))


def all_known_libraries() -> dict[str, int]:
    from calibre.gui2 import gprefs

    lus = gprefs.get('library_usage_stats', {})
    paths = set(lus)
    if prefs['library_path']:
        paths.add(prefs['library_path'])
    added = {}
    for path in paths:
        mdb = os.path.join(path, 'metadata.db')
        if os.path.exists(mdb):
            for c in added:
                if samefile(mdb, os.path.join(c, 'metadata.db')):
                    break
            else:
                added[path] = lus.get(path, 1)
    return added


def export(
    destdir: str,
    library_paths: dict[str, int] | None = None,
    dbmap: dict[str, Cache] | None = None,
    progress1: ProgressCallback | None = None,
    progress2: ProgressCallback | None = None,
    abort: Event | None = None,
) -> None:
    from calibre.db.backend import DB
    from calibre.db.cache import Cache

    if library_paths is None:
        library_paths = all_known_libraries()
    dbmap = dbmap or {}
    dbmap = {os.path.normcase(os.path.abspath(k)): v for k, v in dbmap.items()}
    exporter = Exporter(destdir)
    exporter.metadata['libraries'] = libraries = {}
    total = len(library_paths) + 1
    for i, (lpath, count) in enumerate(library_paths.items()):
        if abort is not None and abort.is_set():
            return
        if progress1 is not None:
            progress1(lpath, i, total)
        key = os.path.normcase(os.path.abspath(lpath))
        db, closedb = dbmap.get(lpath), False
        if db is None:
            db = Cache(DB(lpath, load_user_formatter_functions=False))
            db.init()
            closedb = True
        else:
            db = db.new_api
        db.export_library(key, exporter, progress=progress2, abort=abort)
        if closedb:
            db.close()
        libraries[key] = count
    if progress1 is not None:
        progress1(_('Settings and plugins'), total - 1, total)
    if abort is not None and abort.is_set():
        return
    exporter.export_dir(config_dir, 'config_dir')
    exporter.commit()
    if progress1 is not None:
        progress1(_('Completed'), total, total)


# }}}

# Import {{{


class Chunk(NamedTuple):
    part_num: int
    pos_in_part: int
    size: int
    pos_in_file: int


class Pos:
    def __init__(self, part: int, pos_in_part: int, size: int, importer: Importer) -> None:
        self.size = size
        self.pos_in_file = 0
        self.chunks = chunks = []
        self.open_part = importer.open_part
        self.currently_open_part = None
        self.currently_open_chunk_index = -1

        pos = 0
        while size > 0:
            part_size = importer.size_of_part(part)
            chunk_size = min(size, part_size - pos_in_part)
            if chunk_size > 0:
                chunks.append(Chunk(part, pos_in_part, chunk_size, pos))
                size -= chunk_size
                pos += chunk_size
            part += 1
            pos_in_part = 0

    def close(self) -> None:
        if self.currently_open_part is not None:
            self.currently_open_part.close()
            self.currently_open_part = None
        self.currently_open_chunk_index = -1

    def tell(self) -> int:
        return self.pos_in_file

    def seek(self, amt: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            new_pos_in_file = amt
        if whence == os.SEEK_END:
            new_pos_in_file = self.size + amt
        if whence == os.SEEK_CUR:
            new_pos_in_file = self.pos_in_file + amt
        self.pos_in_file = max(0, min(new_pos_in_file, self.size))
        return self.pos_in_file

    def read(self, size: int | None = None) -> bytes:
        if size is None or size < 0:
            size = self.size
        size = min(size, self.size)
        amt_left = max(0, self.size - self.pos_in_file)
        amt_to_read = min(amt_left, size)
        if amt_to_read <= 0:
            return b''
        start_chunk = max(0, self.currently_open_chunk_index)
        num = len(self.chunks)
        ans = []
        chunk_idx = -1
        for i in range(num):
            chunk_idx = (start_chunk + i) % num
            chunk = self.chunks[chunk_idx]
            if chunk.pos_in_file <= self.pos_in_file < chunk.pos_in_file + chunk.size:
                break
        else:
            raise ValueError(f'No chunk found containing {self.pos_in_file=}')

        while amt_to_read > 0:
            try:
                chunk = self.chunks[chunk_idx]
            except IndexError:
                break
            ans.append(self._read_chunk(chunk, amt_to_read, chunk_idx))
            amt_to_read -= len(ans[-1])
            chunk_idx += 1
        return b''.join(ans)

    def _read_chunk(self, chunk: Chunk, size: int, chunk_idx: int) -> bytes:
        if self.currently_open_chunk_index != chunk_idx or self.currently_open_part is None:
            self.close()
            self.currently_open_part = self.open_part(chunk.part_num)
            self.currently_open_chunk_index = chunk_idx
        offset_from_start_of_chunk = self.pos_in_file - chunk.pos_in_file
        self.currently_open_part.seek(chunk.pos_in_part + offset_from_start_of_chunk, os.SEEK_SET)
        size = min(size, chunk.size - offset_from_start_of_chunk)
        ans = self.currently_open_part.read(size)
        self.pos_in_file += len(ans)
        return ans


class FileSource:
    def __init__(self, start_partnum: int, start_pos: int, size: int, digest: str, description: str, mtime: float | None, importer: Importer) -> None:
        self.size, self.digest, self.description = size, digest, description
        self.mtime = mtime
        self.start = start_pos
        self.start_partnum = start_partnum
        self.pos = Pos(start_partnum, start_pos, size, importer)
        self.hasher = hashlib.sha1()
        self.importer = importer
        self.check_hash = True

    def seekable(self) -> bool:
        return False

    def seek(self, amt: int, whence: int = os.SEEK_SET) -> int:
        assert self.pos is not None
        return self.pos.seek(amt, whence)

    def tell(self) -> int:
        assert self.pos is not None
        return self.pos.tell()

    def read(self, size: int | None = None) -> bytes:
        assert self.pos is not None
        ans = self.pos.read(size)
        if self.check_hash and ans:
            assert self.hasher is not None
            self.hasher.update(ans)
        return ans

    def close(self) -> None:
        if self.check_hash:
            assert self.hasher is not None
            if self.hasher.hexdigest() != self.digest:
                self.importer.corrupted_files.append(self.description)
        self.hasher = None
        assert self.pos is not None
        self.pos.close()
        self.pos = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *a: object) -> None:
        self.close()


def is_safe_relpath(relpath: str) -> bool:
    """Return True if relpath stays inside the folder it is joined to on every platform."""
    if '\0' in relpath or PureWindowsPath(relpath).anchor:
        return False
    return all(part not in ('', '.', '..') for part in relpath.replace('\\', '/').split('/'))


def restored_path_parts(relpath: str) -> tuple[str, ...]:
    """Return the components of relpath as the local filesystem sees them, case folded where it is usually case-insensitive."""
    if iswindows:
        relpath = relpath.replace('\\', '/')
    if iswindows or ismacos:
        relpath = relpath.casefold()
    return tuple(relpath.split('/'))


class LibraryExport(NamedTuple):
    """The validated export metadata for a single library, as used by import_library()."""

    REQUIRED_DATABASES = ('metadata.db',)
    # Older exports can omit these
    OPTIONAL_DATABASES = ('notes.db', 'full-text-search.db')

    total: int
    databases: dict[str, str]
    format_data: dict[int, dict[str, str]]
    extra_files: dict[int, dict[str, str]]

    def referenced_keys(self, library_key: str) -> Iterator[tuple[str, str]]:
        """Yield (description, key) for every file import_library() will read."""
        for name, key in self.databases.items():
            yield f'{name} for {library_key}', key
        for book_map in (self.format_data, self.extra_files):
            for book_id, keymap in book_map.items():
                for key in keymap.values():
                    yield f'book {book_id} in {library_key}', key


class Importer:
    def __init__(self, path_to_export_dir: str) -> None:
        self.corrupted_files = []
        self.duplicate_parts: dict[int, list[str]] = {}
        part_map = {}
        self.tail_size = tail_size = struct.calcsize(Exporter.TAIL_FMT)
        self.version = -1
        # Sort shortest name first so that the original is preferred over
        # copies such as "part-0001 (1).calibre-data"
        for name in sorted(os.listdir(path_to_export_dir), key=lambda n: (len(n), n)):
            # Exclude the "appledouble" files created by macOS.
            # See https://bugs.launchpad.net/calibre/+bug/2117345
            if name.lower().endswith(Exporter.EXT) and not name.startswith('._'):
                path = os.path.join(path_to_export_dir, name)
                with open(path, 'rb') as f:
                    f.seek(0, os.SEEK_END)
                    size_of_part = f.tell()
                    if size_of_part < tail_size:
                        raise ValueError(f'The exported data in {name} is not valid, tail too small')
                    f.seek(-tail_size, os.SEEK_END)
                    raw = f.read()
                part_num, version, is_last = struct.unpack(Exporter.TAIL_FMT, raw)
                if part_num < 1:
                    raise ValueError(f'The exported data in {name} has an invalid part number: {part_num}')
                if part_num in part_map:
                    # Copies of parts are often left behind by file sync
                    # tools, use the original and let verify() report them
                    self.duplicate_parts.setdefault(part_num, [os.path.basename(part_map[part_num][0])]).append(name)
                    continue
                if version > Exporter.VERSION:
                    raise ValueError(
                        f'The exported data in {name} is not valid, version ({version})'
                        ' is higher than maximum supported version. You might need to upgrade calibre first.'
                    )
                part_map[part_num] = path, is_last, size_of_part
                if self.version == -1:
                    self.version = version
                if version != self.version:
                    raise ValueError(f'The exported data in {name} is not valid as it contains a mix of parts with versions: {self.version} and {version}')
        nums = sorted(part_map)
        if not nums:
            raise ValueError(f'No exported data found in: {path_to_export_dir}')
        if nums[0] != 1:
            raise ValueError('The first part of this exported data set is missing')
        if not part_map[nums[-1]][1]:
            raise ValueError('The last part of this exported data set is missing')
        if len(nums) != nums[-1]:
            raise ValueError('There are some parts of the exported data set missing')
        if any(part_map[num][1] for num in nums[:-1]):
            raise ValueError('The exported data set has more than one last part')
        self.part_map, self.part_size_map = {}, {}
        for part_num, (path, is_last, size_of_part) in part_map.items():
            self.part_map[part_num] = path
            self.part_size_map[part_num] = size_of_part
        msf = struct.calcsize(Exporter.MDATA_SZ_FMT)
        offset = tail_size + msf
        with self.open_part(nums[-1]) as f:
            if self.part_size_map[nums[-1]] < offset:
                raise ValueError('The last part is too small to contain export metadata')
            f.seek(-offset, os.SEEK_END)
            (sz,) = struct.unpack(Exporter.MDATA_SZ_FMT, f.read(msf))
            self.metadata_start = self.part_size_map[nums[-1]] - offset - sz
            if self.metadata_start < 0:
                raise ValueError('The export metadata size is larger than the last part')
            f.seek(-sz - offset, os.SEEK_END)
            self.metadata = json.loads(f.read(sz))
            if not isinstance(self.metadata, dict) or not isinstance(self.metadata.get('file_metadata'), dict):
                raise ValueError('The exported data has no valid file metadata')  # ruff: ignore[type-check-without-type-error]
            self.file_metadata = self.metadata['file_metadata']

    def library_export(self, library_key: str) -> LibraryExport:
        """Validate and return the export metadata for a library, raising ValueError if import_library() cannot use it."""
        lm = self.metadata.get(library_key)
        if not isinstance(lm, dict):
            raise ValueError(f'No metadata for the library: {library_key}')  # ruff: ignore[type-check-without-type-error]
        databases = {}
        for name in LibraryExport.REQUIRED_DATABASES + LibraryExport.OPTIONAL_DATABASES:
            if name in lm:
                if not isinstance(lm[name], str):
                    raise ValueError(f'Invalid {name} reference for the library: {library_key}')
                databases[name] = lm[name]
            elif name in LibraryExport.REQUIRED_DATABASES:
                raise ValueError(f'No {name} reference for the library: {library_key}')
        total = lm.get('total')
        if type(total) is not int or total < 0:
            raise ValueError(f'Invalid book count for the library: {library_key}')

        def book_map(name: str, required: bool) -> dict[int, dict[str, str]]:
            if name not in lm and not required:
                return {}
            raw = lm.get(name)
            if not isinstance(raw, dict):
                raise ValueError(f'Invalid {name} for the library: {library_key}')  # ruff: ignore[type-check-without-type-error]
            ans = {}
            for book_id, keymap in raw.items():
                try:
                    num = int(book_id)
                except ValueError:
                    raise ValueError(f'Invalid book id {book_id!r} in {name} for the library: {library_key}') from None
                if not isinstance(keymap, dict) or not all(isinstance(k, str) for k in keymap.values()):
                    raise ValueError(f'Invalid {name} for book {book_id} in the library: {library_key}')
                ans[num] = keymap
            return ans

        return LibraryExport(total, databases, book_map('format_data', True), book_map('extra_files', False))

    def config_files(self) -> list[tuple[str, str]]:
        """Validate the settings file records before using them. An export without settings has no records."""
        entries = self.metadata.get('config_dir', [])
        if not isinstance(entries, list):
            raise ValueError('Invalid configuration file list')  # ruff: ignore[type-check-without-type-error]
        files: list[tuple[str, str]] = []
        file_paths: dict[tuple[str, ...], str] = {}
        folder_paths: dict[tuple[str, ...], str] = {}
        for entry in entries:
            match entry:
                case [str(key), str(relpath)] if relpath:
                    if not is_safe_relpath(relpath):
                        raise ValueError(f'The configuration file path {relpath!r} is not inside the settings folder')
                    if iswindows and ntpath.isreserved(relpath):
                        raise ValueError(f'The configuration file path {relpath!r} is not allowed on Windows')
                    parts = restored_path_parts(relpath)
                    file_paths.setdefault(parts, relpath)
                    for i in range(1, len(parts)):
                        folder_paths.setdefault(parts[:i], relpath)
                    files.append((key, relpath))
                case _:
                    raise ValueError('A configuration file entry must contain a file key and a non-empty path')
        for parts, relpath in file_paths.items():
            if (other := folder_paths.get(parts)) is not None:
                raise ValueError(f'The configuration file path {relpath!r} is also a folder in {other!r}')
        return files

    def libraries(self) -> dict[str, int]:
        """Return the usage count of every exported library, keyed by library key."""
        libraries = self.metadata.get('libraries', {})
        if not isinstance(libraries, dict) or any(type(count) is not int for count in libraries.values()):
            raise ValueError('The list of libraries is not valid')
        return libraries

    def file_layout(self) -> tuple[dict[int, int], dict[int, int], int]:
        """Return the offset of each part in the exported data, the size of file data in each part and the total size."""
        starts, limits, total_size = {}, {}, 0
        last_part = max(self.part_map)
        for num in sorted(self.part_map):
            starts[num] = total_size
            limits[num] = self.metadata_start if num == last_part else self.size_of_part(num)
            total_size += limits[num]
        return starts, limits, total_size

    def check_file_entry(self, key: str, layout: tuple[dict[int, int], dict[int, int], int]) -> tuple[int, str]:
        """Raise ValueError unless the metadata for key describes a file inside the exported data. Return its size and checksum."""
        starts, limits, total_size = layout
        if key not in self.file_metadata:
            raise ValueError(f'Missing file {key}')
        match self.file_metadata[key]:
            case [part, pos, size, digest, _]:
                pass
            case _:
                raise ValueError('Invalid file metadata')
        if any(type(x) is not int for x in (part, pos, size)) or part not in starts or pos < 0 or size < 0:
            raise ValueError('Invalid file position or size')
        if pos > limits[part] or starts[part] + pos + size > total_size:
            raise ValueError('File extends outside the exported data')
        if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{40}', digest) is None:
            raise ValueError('Invalid file checksum')
        return size, digest

    def check_references(self, references: Iterable[tuple[str, str]]) -> None:
        """Raise ValueError unless every referenced file has valid metadata, without reading the files."""
        layout = self.file_layout()
        for desc, key in references:
            try:
                self.check_file_entry(key, layout)
            except ValueError as err:
                raise ValueError(f'{desc}: {err}') from None

    def restorable_config_files(self) -> list[tuple[str, str]]:
        """Return the settings file records, raising ValueError unless every record can be restored."""
        files = self.config_files()
        self.check_references(('config_dir', key) for key, _ in files)
        return files

    def check_restorable(self, library_keys: Iterable[str]) -> None:
        """Raise ValueError if import_data() would fail on the metadata for these libraries or the settings."""
        self.libraries()
        self.restorable_config_files()
        for library_key in library_keys:
            self.check_references(self.library_export(library_key).referenced_keys(library_key))

    def verify(self, progress: Callable[[str, int, int], object] | None = None) -> list[str]:
        """Read every exported file and return errors, without restoring data."""
        errors = [f'Part {num} is duplicated in: {", ".join(names)}' for num, names in sorted(self.duplicate_parts.items())]
        references: list[tuple[str, str]] = []
        try:
            references.extend(('config_dir', key) for key, _ in self.config_files())
        except ValueError as err:
            errors.append(f'Invalid export metadata: config_dir: {err}')
        try:
            libraries = self.libraries()
        except ValueError as err:
            errors.append(f'Invalid export metadata: {err}')
            libraries = {}
        for library_key in libraries:
            try:
                references.extend(self.library_export(library_key).referenced_keys(library_key))
            except ValueError as err:
                errors.append(f'Invalid export metadata: {err}')
        for desc, key in references:
            if key not in self.file_metadata:
                errors.append(f'{desc}: Missing file {key}')
        layout = self.file_layout()
        for i, key in enumerate(self.file_metadata, 1):
            if progress is not None:
                progress(key, i, len(self.file_metadata))
            try:
                size, digest = self.check_file_entry(key, layout)
                hasher, count = hashlib.sha1(), 0
                with self.start_file(key, key) as src:
                    src.check_hash = False
                    while chunk := src.read(1024 * 1024):
                        hasher.update(chunk)
                        count += len(chunk)
                if count != size:
                    raise ValueError(f'Expected {size} bytes, read {count}')
                if hasher.hexdigest() != digest:
                    raise ValueError('Checksum mismatch')
            except (OSError, ValueError, TypeError, KeyError, OverflowError) as err:
                errors.append(f'{key}: {err}')
        return errors

    def size_of_part(self, num: int) -> int:
        return self.part_size_map[num] - self.tail_size

    def open_part(self, num: int) -> io.BufferedReader:
        return open(self.part_map[num], 'rb')

    def start_file(self, key: str, description: str) -> FileSource:
        partnum, pos, size, digest, mtime = self.file_metadata[key]
        return FileSource(partnum, pos, size, digest, description, mtime, self)

    def save_file(self, key: str, description: str, output_path: str) -> None:
        with open(output_path, 'wb') as dest, self.start_file(key, description) as src:
            shutil.copyfileobj(src, dest)

    def export_config(self, base_dir: str, library_usage_stats: Counter[str]) -> None:
        root = os.path.realpath(base_dir)
        targets = []
        for key, relpath in self.restorable_config_files():
            path = os.path.join(root, relpath.replace('/', os.sep))
            # Check the path the OS will actually use, in case the textual checks in config_files() missed a platform quirk
            resolved = os.path.realpath(path)
            if resolved == root or os.path.commonpath((root, resolved)) != root:
                raise ValueError(f'The configuration file path {relpath!r} is not inside the settings folder')
            targets.append((key, relpath, path))
        for key, relpath, path in targets:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with self.start_file(key, relpath) as f, open(path, 'wb') as dest:
                shutil.copyfileobj(f, dest)
        gpath = os.path.join(base_dir, 'global.py')
        try:
            with open(gpath, 'rb') as f:
                raw = f.read()
        except OSError:
            raw = b''
        try:
            lpath = library_usage_stats.most_common(1)[0][0]
        except Exception:
            lpath = None
        c = create_global_prefs(StringConfig(raw, 'calibre wide preferences'))
        c.set('installation_uuid', str(uuid.uuid4()))
        c.set('library_path', lpath)
        raw = c.src
        if not isinstance(raw, bytes):
            raw = raw.encode('utf-8')
        with open(gpath, 'wb') as f:
            f.write(raw)
        gprefs = JSONConfig('gui', base_path=base_dir)
        gprefs['library_usage_stats'] = dict(library_usage_stats)


def remove_staging_dir(path: str) -> None:
    def make_writable_and_retry(func: Callable[[str], object], failed_path: str, exc: BaseException) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        if not isinstance(exc, PermissionError):
            raise exc
        # The previous settings can contain read-only files or folders, which
        # rmtree cannot remove without first making them writable
        try:
            parent = os.path.dirname(failed_path)
            # Never change permissions outside the staging folder
            if parent == path or parent.startswith(path + os.sep):
                os.chmod(parent, os.stat(parent).st_mode | stat.S_IRWXU)
            if not os.path.islink(failed_path):
                os.chmod(failed_path, os.stat(failed_path).st_mode | stat.S_IRWXU)
            func(failed_path)
        except OSError as err:
            raise err from exc

    try:
        retry_on_fail(partial(shutil.rmtree, onexc=make_writable_and_retry), path, count=3 if iswindows else 1, sleep_time=1)
    except OSError as err:
        prints(f'Failed to remove the temporary settings folder {path} with error: {error_message(err)}', file=sys.stderr)


def import_data(
    importer: Importer,
    library_path_map: Mapping[str, str],
    config_location: str | None = None,
    progress1: ProgressCallback | None = None,
    progress2: ProgressCallback | None = None,
    abort: Event | None = None,
) -> None:
    from calibre.db.cache import import_library

    # Reject unusable metadata before anything is written, rather than after the libraries are imported
    importer.check_restorable(library_path_map)
    library_counts = importer.libraries()
    config_location = config_location or config_dir
    config_location = os.path.abspath(os.path.realpath(config_location))
    total = len(library_path_map) + 1
    library_usage_stats = Counter()
    for i, (library_key, dest) in enumerate(library_path_map.items()):
        if abort is not None and abort.is_set():
            return
        if isinstance(dest, bytes):
            dest = dest.decode(filesystem_encoding)
        if progress1 is not None:
            progress1(dest, i, total)
        try:
            os.makedirs(dest)
        except OSError as err:
            if err.errno != errno.EEXIST:
                raise
        if not os.path.isdir(dest):
            raise ValueError(f'{dest} is not a directory')
        cache = import_library(library_key, importer, dest, progress=progress2, abort=abort)
        if cache is None:  # aborted
            return
        cache.close()
        stats_key = os.path.abspath(dest).replace(os.sep, '/')
        library_usage_stats[stats_key] = library_counts.get(library_key, 1)
    if progress1 is not None:
        progress1(_('Settings and plugins'), total - 1, total)

    if abort is not None and abort.is_set():
        return
    staging = tempfile.mkdtemp(prefix='calibre-settings-import-', dir=os.path.dirname(config_location))
    base_dir = os.path.join(staging, 'new')
    backup = os.path.join(staging, 'previous')
    try:
        os.mkdir(base_dir, mode=CONFIG_DIR_MODE)
        importer.export_config(base_dir, library_usage_stats)
        if os.path.lexists(config_location):
            retry_on_fail(os.rename, config_location, backup, count=2 if iswindows else 1, sleep_time=1)
        retry_on_fail(os.rename, base_dir, config_location, count=2, sleep_time=2)
    except BaseException as original_err:
        # base_dir only disappears once it has been renamed to config_location,
        # so only roll back if the new settings were not installed.
        if os.path.lexists(backup) and os.path.lexists(base_dir):
            try:
                retry_on_fail(os.rename, backup, config_location, count=2, sleep_time=1)
            except OSError as err:
                remove_staging_dir(base_dir)
                msg = _('Failed to install the restored settings with error: {0}. Could not restore the previous settings, they are preserved at: {1}').format(
                    error_message(original_err) or type(original_err).__name__, backup
                )
                if not isinstance(original_err, Exception):
                    # Let interrupts such as KeyboardInterrupt propagate unchanged,
                    # but still tell the user where the previous settings are
                    prints(msg, file=sys.stderr)
                    raise original_err from err
                raise OSError(msg) from err
        remove_staging_dir(staging)
        raise
    remove_staging_dir(staging)
    from calibre.gui2 import gprefs

    gprefs.refresh()

    if progress1 is not None:
        progress1(_('Completed'), total, total)


def test_import(export_dir: str = '/t/ex', import_dir: str = '/t/imp') -> None:
    importer = Importer(export_dir)
    if os.path.exists(import_dir):
        shutil.rmtree(import_dir)
    os.mkdir(import_dir)
    import_data(
        importer,
        {k: os.path.join(import_dir, os.path.basename(k)) for k in importer.metadata['libraries'] if 'largelib' not in k},
        config_location=os.path.join(import_dir, 'calibre-config'),
        progress1=print,
        progress2=print,
    )


def cli_report(*args: object, **kw: Unpack[PrintKwargs]) -> None:
    try:
        prints(*args, **kw)
    except OSError:
        pass


def input_unicode(prompt: str) -> str:
    ans = input(prompt)
    if isinstance(ans, bytes):
        ans = ans.decode(sys.stdin.encoding)
    return ans


def run_exporter(export_dir: str | None = None, args: list[str] | None = None, check_known_libraries: bool = True) -> None:
    if args:
        if len(args) < 2:
            raise SystemExit('You must specify the export folder and libraries to export')
        export_dir = args[0]
        if not os.path.exists(export_dir):
            os.makedirs(export_dir)
        if os.listdir(export_dir):
            raise SystemExit(f'{export_dir} is not empty')
        all_libraries = {os.path.normcase(os.path.abspath(path)): lus for path, lus in all_known_libraries().items()}
        if 'all' in args[1:]:
            libraries = set(all_libraries)
        else:
            libraries = {os.path.normcase(os.path.abspath(os.path.expanduser(path))) for path in args[1:]}
        if check_known_libraries and libraries - set(all_libraries):
            raise SystemExit('Unknown library: ' + tuple(libraries - set(all_libraries))[0])
        libraries = {p: all_libraries.get(p, 1) for p in libraries}
        print('Exporting libraries:', ', '.join(sorted(libraries)), 'to:', export_dir)
        export(export_dir, progress1=cli_report, progress2=cli_report, library_paths=libraries)
        return

    export_dir = export_dir or input_unicode('Enter path to an empty folder (all exported data will be saved inside it): ').rstrip('\r')
    if not os.path.exists(export_dir):
        os.makedirs(export_dir)
    if not os.path.isdir(export_dir):
        raise SystemExit(f'{export_dir} is not a folder')
    if os.listdir(export_dir):
        raise SystemExit(f'{export_dir} is not empty')
    library_paths = {}
    for lpath, lus in all_known_libraries().items():
        if input_unicode(f'Export the library {lpath} [y/n]: ').strip().lower() == 'y':
            library_paths[lpath] = lus
    if library_paths:
        export(export_dir, progress1=cli_report, progress2=cli_report, library_paths=library_paths)
    else:
        raise SystemExit('No libraries selected for export')


def run_verifier(export_dir: str) -> int:
    try:
        importer = Importer(os.path.abspath(os.path.expanduser(export_dir)))
        # Only report per file progress interactively, to keep the output of
        # backup scripts small
        errors = importer.verify(progress=cli_report if sys.stdout.isatty() else None)
    except (OSError, ValueError, struct.error) as err:
        prints(_('Verification failed: {}').format(err), file=sys.stderr)
        return 1
    if errors:
        for err in errors:
            prints(err, file=sys.stderr)
        prints(_('Verification failed with {} errors').format(len(errors)), file=sys.stderr)
        return 1
    prints(_('Verified all {} exported files').format(len(importer.file_metadata)))
    return 0


def run_importer() -> None:
    export_dir = input_unicode('Enter path to folder containing previously exported data: ').rstrip('\r')
    if not os.path.isdir(export_dir):
        raise SystemExit(f'{export_dir} is not a folder')
    try:
        importer = Importer(export_dir)
    except ValueError as err:
        raise SystemExit(error_message(err))

    import_dir = input_unicode('Enter path to an empty folder (all libraries will be created inside this folder): ').rstrip('\r')
    if not os.path.exists(import_dir):
        os.makedirs(import_dir)
    if not os.path.isdir(import_dir):
        raise SystemExit(f'{import_dir} is not a folder')
    if os.listdir(import_dir):
        raise SystemExit(f'{import_dir} is not empty')
    # Libraries from different folders can have the same folder name, give
    # each its own folder so that they do not overwrite each other
    library_path_map, used_names = {}, set()
    for k in importer.metadata['libraries']:
        base = name = os.path.basename(k)
        n = 1
        while name.lower() in used_names:
            n += 1
            name = f'{base} {n}'
        used_names.add(name.lower())
        library_path_map[k] = os.path.join(import_dir, name)
        if name != base:
            prints(f'The library {k} will be created in {library_path_map[k]}')
    import_data(
        importer,
        library_path_map,
        progress1=cli_report,
        progress2=cli_report,
    )


# }}}

if __name__ == '__main__':
    export(sys.argv[-1], progress1=print, progress2=print)
