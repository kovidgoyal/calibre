#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import fnmatch
import os
import re
import traceback
import unicodedata
from contextlib import suppress
from typing import TYPE_CHECKING

from calibre.constants import filesystem_encoding
from calibre.db.constants import COVER_FILE_NAME, DATA_DIR_NAME, METADATA_FILE_NAME, NOTES_DIR_NAME, TRASH_DIR_NAME
from calibre.ebooks import BOOK_EXTENSIONS
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from calibre.db.legacy import LibraryDatabase

EBOOK_EXTENSIONS = frozenset(BOOK_EXTENSIONS)
NORMALS = frozenset({METADATA_FILE_NAME, COVER_FILE_NAME, DATA_DIR_NAME})
IGNORE_AT_TOP_LEVEL = frozenset({
    'metadata.db',
    'metadata_db_prefs_backup.json',
    'metadata_pre_restore.db',
    'full-text-search.db',
    TRASH_DIR_NAME,
    NOTES_DIR_NAME,
})


def stored_name(parent: str, name: str) -> str:
    """
    The name calibre stores for the entry name listed in the folder parent.
    calibre writes names composed (NFC), but some filesystems, such as HFS+,
    list them decomposed. The composed name is used when it refers to the same
    entry, so that such names are not reported as unknown.
    """
    composed = unicodedata.normalize('NFC', name)
    if composed != name:
        with suppress(OSError):
            if os.path.samefile(os.path.join(parent, name), os.path.join(parent, composed)):
                return composed
    return name


'''
Checks fields:
- name of array containing info
- user-readable name of info
- can be deleted (can be checked)
- can be fixed. In this case, the name of the fix method is derived from the
  array name
'''

CHECKS = [
    ('invalid_titles', _('Invalid titles'), True, False),
    ('extra_titles', _('Extra titles'), True, False),
    ('invalid_authors', _('Invalid authors'), True, False),
    ('extra_authors', _('Extra authors'), True, False),
    ('missing_formats', _('Missing book formats'), False, True),
    ('extra_formats', _('Extra book formats'), True, False),
    ('extra_files', _('Unknown files in books'), True, False),
    ('missing_covers', _('Missing cover files'), False, True),
    ('extra_covers', _('Cover files not in database'), True, True),
    ('malformed_formats', _('Malformed formats'), False, True),  # need to be perform before malformed_paths
    ('malformed_paths', _('Malformed book paths'), False, True),
    ('failed_folders', _('Folders raising exception'), False, False),
]


class CheckLibrary:
    def __init__(self, library_path: str | bytes, db: LibraryDatabase) -> None:
        if isinstance(library_path, bytes):
            library_path = library_path.decode(filesystem_encoding)
        self.src_library_path = os.path.abspath(library_path)
        self.db = db

        self.is_case_sensitive = db.is_case_sensitive

        self.all_authors = frozenset(x[1] for x in db.all_authors())
        self.all_ids = frozenset(id_ for id_ in db.all_ids())
        self.all_dbpaths = frozenset(self.dbpath(id_) for id_ in self.all_ids)
        self.all_lc_dbpaths = frozenset(f.lower() for f in self.all_dbpaths)

        self.db_id_regexp = re.compile(r'^.* \((\d+)\)$')

        self.dirs = []
        self.book_dirs = []

        self.malformed_paths = []
        self.malformed_paths_ids = set()
        self.malformed_formats = []
        self.invalid_authors = []
        self.extra_authors = []

        self.invalid_titles = []
        self.extra_titles = []

        self.unknown_book_files = []
        self.missing_formats = []
        self.extra_formats = []
        self.extra_files = []

        self.missing_covers = []
        self.extra_covers = []

        self.failed_folders: list[tuple[str, str, list[str]]] = []

    def dbpath(self, id_: int) -> str:
        return self.db.path(id_, index_is_id=True)

    @property
    def errors_occurred(self) -> list[tuple[str, str, list[str]]]:
        return self.failed_folders

    def ignore_name(self, filename: str) -> bool:
        return any(fnmatch.fnmatch(filename, filespec) for filespec in self.ignore_names)

    def scan_library(self, name_ignores: Iterable[str], extension_ignores: Iterable[str]) -> None:
        self.ignore_names = frozenset(name_ignores)
        self.ignore_ext = frozenset('.' + e for e in extension_ignores)

        lib = self.src_library_path
        for auth_dir in os.listdir(lib):
            auth_dir = stored_name(lib, auth_dir)
            if self.ignore_name(auth_dir) or auth_dir in IGNORE_AT_TOP_LEVEL:
                continue
            auth_path = os.path.join(lib, auth_dir)
            # First check: author must be a directory
            if not os.path.isdir(auth_path):
                self.invalid_authors.append((auth_dir, auth_dir, 0))
                continue

            # Look for titles in the author directories
            found_titles = False
            try:
                for title_dir in os.listdir(auth_path):
                    title_dir = stored_name(auth_path, title_dir)
                    if self.ignore_name(title_dir):
                        continue
                    title_path = os.path.join(auth_path, title_dir)
                    db_path = os.path.join(auth_dir, title_dir)
                    m = self.db_id_regexp.search(title_dir)
                    # Second check: title must have an ID and must be a directory
                    if m is None or not os.path.isdir(title_path):
                        self.invalid_titles.append((auth_dir, db_path, 0))
                        continue

                    id_ = m.group(1)
                    # Third check: the id_ must be in the DB and the paths must match
                    if self.is_case_sensitive:
                        if db_path not in self.all_dbpaths:
                            if int(id_) not in self.all_ids or os.path.exists(os.path.join(lib, self.dbpath(int(id_)))):
                                self.extra_titles.append((title_dir, db_path, 0))
                                continue
                            else:
                                self.malformed_paths.append((db_path, db_path, id_))
                                self.malformed_paths_ids.add(int(id_))
                    elif int(id_) not in self.all_ids or db_path.lower() not in self.all_lc_dbpaths:
                        self.extra_titles.append((title_dir, db_path, 0))
                        continue

                    # Record the book to check its formats
                    self.book_dirs.append((db_path, title_dir, id_))
                    found_titles = True
            except Exception:
                traceback.print_exc()
                # Sort-of check: exception processing directory
                self.failed_folders.append((auth_dir, traceback.format_exc(), []))

            # Fourth check: author directories that contain no titles
            if not found_titles:
                self.extra_authors.append((auth_dir, auth_dir, 0))

        for x in self.book_dirs:
            try:
                self.process_book(lib, x)
            except Exception:
                traceback.print_exc()
                # Sort-of check: exception processing directory
                self.failed_folders.append((x[0], traceback.format_exc(), []))

        # Check for formats and covers in db for book dirs that are gone
        for id_ in self.all_ids:
            path = self.dbpath(id_)
            if not os.path.exists(os.path.join(lib, path)):
                if self.is_case_sensitive and id_ in self.malformed_paths_ids:
                    continue

                title_dir = os.path.basename(path)
                book_formats = frozenset(x for x in self.db.format_files(id_, index_is_id=True))
                for fmt in book_formats:
                    self.missing_formats.append((title_dir, os.path.join(path, fmt[0] + '.' + fmt[1].lower()), id_))
                if self.db.has_cover(id_):
                    self.missing_covers.append((title_dir, os.path.join(path, COVER_FILE_NAME), id_))

    def is_ebook_file(self, filename: str) -> bool:
        ext = os.path.splitext(filename)[1]
        if not ext:
            return False
        ext = ext[1:].lower()
        ext = ext.removeprefix('original_')
        return ext in EBOOK_EXTENSIONS

    def process_book(self, lib: str, book_info: tuple[str, str, str]) -> None:
        db_path, title_dir, book_id = book_info
        book_dir = os.path.join(lib, db_path)
        filenames = frozenset(
            f
            for f in (stored_name(book_dir, x) for x in os.listdir(book_dir))
            if not self.ignore_name(f) and (os.path.splitext(f)[1] not in self.ignore_ext or f == COVER_FILE_NAME)
        )
        book_id = int(book_id)
        formats = frozenset(filter(self.is_ebook_file, filenames))
        formats_lower = frozenset(map(str.lower, filenames))
        book_formats = frozenset(x[0] + '.' + x[1].lower() for x in self.db.format_files(book_id, index_is_id=True))

        if self.is_case_sensitive:
            unknowns = frozenset(filenames - formats - NORMALS)
            missing = book_formats - formats
            missing_lower = frozenset(map(str.lower, missing))

            # Check: any books that aren't formats or normally there?
            for fn in unknowns:
                if fn in missing:  # An unknown format correctly registered
                    continue
                self.extra_files.append((title_dir, os.path.join(db_path, fn), book_id))

            # Check: any book formats that should be there?
            for fn in missing:
                if fn in unknowns:  # An unknown format correctly registered
                    continue
                if fn.lower() in formats_lower:  # An known format that is malformed
                    pass
                else:
                    self.missing_formats.append((title_dir, os.path.join(db_path, fn), book_id))

            # Check: any book formats that shouldn't be there?
            extra = formats - book_formats - NORMALS
            for e in extra:
                if e.lower() in missing_lower:
                    self.malformed_formats.append((title_dir, os.path.join(db_path, e), book_id))
                else:
                    self.extra_formats.append((title_dir, os.path.join(db_path, e), book_id))
        else:

            def lc_map(fnames: Iterable[str], fset: Collection[str]) -> dict[str, str]:
                fn = {}
                for f in fnames:
                    ff = f.lower()
                    if ff in fset:
                        fn[ff] = f
                return fn

            filenames_lc = frozenset(f.lower() for f in filenames)
            formats_lc = frozenset(f.lower() for f in formats)
            unknowns = frozenset(filenames_lc - formats_lc - NORMALS)
            book_formats_lc = frozenset(f.lower() for f in book_formats)
            missing = book_formats_lc - formats_lc

            # Check: any books that aren't formats or normally there?
            for lcfn, ccfn in lc_map(filenames, unknowns).items():
                if lcfn in missing:  # An unknown format correctly registered
                    continue
                self.extra_files.append((title_dir, os.path.join(db_path, ccfn), book_id))

            # Check: any book formats that should be there?
            for lcfn, ccfn in lc_map(book_formats, missing).items():
                if lcfn in unknowns:  # An unknown format correctly registered
                    continue
                self.missing_formats.append((title_dir, os.path.join(db_path, ccfn), book_id))

            # Check: any book formats that shouldn't be there?
            extra = formats_lc - book_formats_lc - NORMALS
            for e in lc_map(formats, extra):
                self.extra_formats.append((title_dir, os.path.join(db_path, e), book_id))

        # check cached has_cover
        if self.db.has_cover(book_id):
            if COVER_FILE_NAME not in filenames:
                self.missing_covers.append((title_dir, os.path.join(db_path, COVER_FILE_NAME), book_id))
        elif COVER_FILE_NAME in filenames:
            self.extra_covers.append((title_dir, os.path.join(db_path, COVER_FILE_NAME), book_id))
