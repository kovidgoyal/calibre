#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

import os
import sys
from contextlib import contextmanager
from optparse import OptionGroup, OptionValueError
from typing import TYPE_CHECKING, Any, cast

from calibre import prints
from calibre.db.adding import cdb_find_in_dir, cdb_recursive_find, compile_rule, create_format_map, run_import_plugins, run_import_plugins_before_metadata
from calibre.db.utils import find_identical_books
from calibre.ebooks.metadata import MetaInformation, string_to_authors
from calibre.ebooks.metadata.book.serialize import metadata_from_client, read_cover, serialize_cover
from calibre.ebooks.metadata.meta import get_metadata, metadata_from_formats, opf_cover_path
from calibre.ebooks.metadata.opf import get_metadata as get_opf_metadata
from calibre.ptempfile import TemporaryDirectory
from calibre.srv.changes import books_added, formats_added
from calibre.srv.utils import is_recipe_fmt
from calibre.utils.localization import _, canonicalize_lang
from calibre.utils.short_uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
    from optparse import Option, Values
    from typing import IO

    from calibre.db.cache import Cache
    from calibre.db.cli.main import DBContext
    from calibre.db.utils import IdenticalBooksData
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.srv.changes import ChangeEvent
    from calibre.utils.config import OptionParser

readonly = False
version = 0  # change this if you change signature of implementation()


def empty(db: Cache, notify_changes: Callable[[ChangeEvent], None] | None, is_remote: bool, args: Sequence[Metadata]) -> tuple[list[int], bool]:
    mi = metadata_from_client(args[0], db.field_metadata) if is_remote else args[0]
    ids, duplicates = db.add_books([(mi, {})])
    if is_remote:
        notify_changes(books_added(ids))  # ty: ignore[not-callable]
    db.dump_metadata(book_ids=ids)
    return ids, bool(duplicates)


_cache: tuple[tuple[str, str], Any] = (('', ''), None)


def cached_identical_book_data(db: Cache, request_id: str) -> IdenticalBooksData:
    global _cache
    key = db.library_id, request_id
    if _cache[0] != key:
        _cache = key, db.data_for_find_identical_books()
    return _cache[1]


def do_adding(
    db: Cache,
    request_id: str,
    notify_changes: Callable[[ChangeEvent], None] | None,
    is_remote: bool,
    mi: Metadata,
    format_map: dict[str, str],
    add_duplicates: bool,
    oautomerge: str,
) -> tuple[set[int], set[int], list[tuple[Metadata, Mapping[str, str | IO[bytes]]]]]:
    identical_book_list, added_ids, updated_ids = set(), set(), set()
    duplicates = []
    identical_books_data = None
    if is_remote:
        for fmt in format_map:
            if is_recipe_fmt(fmt):
                raise ValueError('Cannot use the add interface to add recipe files, as they allow code execution')

    def add_format(book_id: int, fmt: str) -> None:
        db.add_format(book_id, fmt, format_map[fmt], replace=True, run_hooks=False)
        updated_ids.add(book_id)

    def add_book() -> None:
        nonlocal added_ids
        added_ids_, duplicates_ = db.add_books([(mi, format_map)], add_duplicates=True, run_hooks=False)
        added_ids |= set(added_ids_)
        duplicates.extend(duplicates_)

    if oautomerge != 'disabled' or not add_duplicates:
        identical_books_data = cached_identical_book_data(db, request_id)
        identical_book_list = find_identical_books(mi, identical_books_data)

    if oautomerge != 'disabled':
        if identical_book_list:
            needs_add = False
            duplicated_formats = set()
            for book_id in identical_book_list:
                book_formats = {q.upper() for q in db.formats(book_id)}
                input_formats = {q.upper(): q for q in format_map}
                common_formats = book_formats & set(input_formats)
                if not common_formats:
                    for x, format in input_formats.items():
                        add_format(book_id, format)
                else:
                    new_formats = set(input_formats) - book_formats
                    if new_formats:
                        for x in new_formats:
                            add_format(book_id, input_formats[x])
                    if oautomerge == 'overwrite':
                        for x in common_formats:
                            add_format(book_id, input_formats[x])
                    elif oautomerge == 'ignore':
                        for x in common_formats:
                            duplicated_formats.add(input_formats[x])
                    elif oautomerge == 'new_record':
                        needs_add = True
            if needs_add:
                add_book()
            if duplicated_formats:
                duplicates.append((mi, {x: format_map[x] for x in duplicated_formats}))
        else:
            add_book()
    elif identical_book_list:
        duplicates.append((mi, format_map))
    else:
        add_book()
    if added_ids and identical_books_data is not None:
        for book_id in added_ids:
            db.update_data_for_find_identical_books(book_id, identical_books_data)

    if is_remote:
        notify_changes(books_added(added_ids))  # ty: ignore[not-callable]
        if updated_ids:
            notify_changes(formats_added({book_id: tuple(format_map) for book_id in updated_ids}))  # ty: ignore[not-callable]
    db.dump_metadata(book_ids=added_ids | updated_ids)
    return added_ids, updated_ids, duplicates


def book(
    db: Cache,
    notify_changes: Callable[[ChangeEvent], None] | None,
    is_remote: bool,
    args: tuple[
        str | tuple[str, bytes],
        str,
        str,
        bool,
        str | None,
        list[str],
        str | None,
        list[str],
        str | None,
        float,
        tuple[str | None, bytes] | None,
        dict[str, str],
        list[str],
        str,
        str,
    ],
) -> tuple[set[int], set[int], bool, str]:
    (
        data,
        fname,
        fmt,
        add_duplicates,
        otitle,
        oauthors,
        oisbn,
        otags,
        oseries,
        oseries_index,
        ocover,
        oidentifiers,
        olanguages,
        oautomerge,
        request_id,
    ) = args
    with add_ctx(), TemporaryDirectory('add-single') as tdir, run_import_plugins_before_metadata(tdir):
        if is_remote:
            # sanitise to avoid path traversal
            fname = fname.replace('/', '').replace('\\', '')
            with open(os.path.join(tdir, fname), 'wb') as f:
                f.write(data[1])  # ty: ignore[invalid-argument-type]
            path = f.name
        else:
            path = data
        path = run_import_plugins([path])[0]  # ty: ignore[invalid-argument-type]
        fmt = os.path.splitext(path)[1]
        fmt = (fmt[1:] if fmt else None) or 'unknown'
        with open(path, 'rb') as stream:
            mi = get_metadata(stream, stream_type=fmt, use_libprs_metadata=True)
        if not mi.title:
            mi.title = os.path.splitext(os.path.basename(path))[0]
        if not mi.authors:
            mi.authors = [_('Unknown')]
        if oidentifiers:
            ids = mi.get_identifiers()
            ids.update(oidentifiers)
            mi.set_identifiers(ids)
        for x in ('title', 'authors', 'isbn', 'tags', 'series', 'languages'):
            val = locals()['o' + x]
            if val:
                setattr(mi, x, val)
        if oseries:
            mi.series_index = oseries_index
        if ocover:
            mi.cover = None
            mi.cover_data = ocover

        identical_book_list, added_ids, updated_ids = set(), set(), set()
        duplicates = []
        identical_books_data = None
        added_ids, updated_ids, duplicates = do_adding(db, request_id, notify_changes, is_remote, mi, {fmt: path}, add_duplicates, oautomerge)

    return added_ids, updated_ids, bool(duplicates), mi.title


def format_group(
    db: Cache,
    notify_changes: Callable[[ChangeEvent], None] | None,
    is_remote: bool,
    args: tuple[Sequence[str] | Sequence[tuple[str, bytes]], bool, str, str, bytes | None],
) -> tuple[str | None, set[int], set[int], bool]:
    formats, add_duplicates, oautomerge, request_id, cover_data = args
    with add_ctx(), TemporaryDirectory('add-multiple') as tdir, run_import_plugins_before_metadata(tdir):
        updated_ids = {}
        if is_remote:
            paths = []
            for name, data in formats:
                with open(os.path.join(tdir, os.path.basename(name.replace('\\', os.sep))), 'wb') as f:
                    f.write(data)  # ty: ignore[invalid-argument-type]
                paths.append(f.name)
        else:
            paths = list(formats)
        paths = run_import_plugins(paths)  # ty: ignore[invalid-argument-type]
        mi = metadata_from_formats(paths)
        if mi.title is None:
            return None, set(), set(), False
        if cover_data and not mi.cover_data[1]:
            mi.cover_data = 'jpeg', cover_data
        format_map = create_format_map(paths)
        added_ids, updated_ids, duplicates = do_adding(db, request_id, notify_changes, is_remote, mi, format_map, add_duplicates, oautomerge)
        return mi.title, set(added_ids), set(updated_ids), bool(duplicates)


def implementation(
    db: Cache, notify_changes: Callable[[ChangeEvent], None] | None, action: str, *args: object
) -> tuple[list[int], bool] | tuple[set[int], set[int], bool, str] | tuple[str | None, set[int], set[int], bool]:
    is_remote = notify_changes is not None
    # action can come from an untrusted content server client
    if action not in ('book', 'empty', 'format_group'):
        raise KeyError(f'Unknown action: {action!r}')
    func = globals()[action]
    return func(db, notify_changes, is_remote, args)


def do_add_empty(
    dbctx: DBContext,
    title: str | None,
    authors: list[str],
    isbn: str | None,
    tags: list[str],
    series: str | None,
    series_index: float,
    cover: str | None,
    identifiers: dict[str, str],
    languages: list[str],
) -> None:
    mi = MetaInformation(None)
    if title is not None:
        mi.title = title
    if authors:
        mi.authors = authors
    if identifiers:
        mi.set_identifiers(identifiers)
    if isbn:
        mi.isbn = isbn
    if tags:
        mi.tags = tags
    if series:
        mi.series, mi.series_index = series, series_index
    if cover:
        mi.cover = cover
    if languages:
        mi.languages = languages
    ids, duplicates = cast('tuple[list[int], bool]', dbctx.run('add', 'empty', read_cover(mi)))
    prints(_('Added book ids: %s') % ','.join(map(str, ids)))


@contextmanager
def add_ctx() -> Generator[None]:
    orig = sys.stdout
    yield
    sys.stdout = orig


def do_add(
    dbctx: DBContext,
    paths: Iterable[str],
    one_book_per_directory: bool,
    recurse: bool,
    add_duplicates: bool,
    otitle: str | None,
    oauthors: list[str],
    oisbn: str | None,
    otags: list[str],
    oseries: str | None,
    oseries_index: float,
    ocover: str | None,
    oidentifiers: dict[str, str],
    olanguages: list[str],
    compiled_rules: Sequence[tuple[Callable[[str], bool], bool]],
    oautomerge: str,
) -> None:
    request_id = uuid4()
    with add_ctx():
        files, dirs = [], []
        for path in paths:
            path = os.path.abspath(path)
            if os.path.isdir(path):
                dirs.append(path)
            elif os.path.exists(path):
                files.append(path)
            else:
                prints(path, 'not found')

        file_duplicates, added_ids, merged_ids = [], set(), set()
        for book in files:
            fmt = os.path.splitext(book)[1]
            fmt = fmt[1:] if fmt else None
            if not fmt:
                continue
            aids, mids, dups, book_title = cast(
                'tuple[Iterable[int], Iterable[int], bool, str]',
                dbctx.run(
                    'add',
                    'book',
                    dbctx.path(book),
                    os.path.basename(book),
                    fmt,
                    add_duplicates,
                    otitle,
                    oauthors,
                    oisbn,
                    otags,
                    oseries,
                    oseries_index,
                    serialize_cover(ocover) if ocover else None,
                    oidentifiers,
                    olanguages,
                    oautomerge,
                    request_id,
                ),
            )
            added_ids |= set(aids)
            merged_ids |= set(mids)

            if dups:
                file_duplicates.append((book_title, book))

        dir_dups = []
        scanner = cdb_recursive_find if recurse else cdb_find_in_dir
        for dpath in dirs:
            for formats in scanner(dpath, one_book_per_directory, compiled_rules):
                cover_data = None
                for fmt in formats:
                    if fmt.lower().endswith('.opf'):
                        with open(fmt, 'rb') as f:
                            mi = get_opf_metadata(f)[0]
                        if mi.cover_data[1]:
                            cover_data = mi.cover_data[1]
                        elif cpath := opf_cover_path(mi, fmt):
                            try:
                                with open(cpath, 'rb') as f:
                                    cover_data = f.read()
                            except OSError:
                                pass

                book_title, ids, mids, dups = cast(
                    'tuple[str | None, Iterable[int], Iterable[int], bool]',
                    dbctx.run(
                        'add',
                        'format_group',
                        tuple(map(dbctx.path, formats)),
                        add_duplicates,
                        oautomerge,
                        request_id,
                        cover_data,
                    ),
                )
                if book_title is not None:
                    added_ids |= set(ids)
                    merged_ids |= set(mids)
                    if dups:
                        dir_dups.append((book_title, formats))

        sys.stdout = sys.__stdout__

        if dir_dups or file_duplicates:
            prints(
                _('The following books were not added as they already exist in the database (see --duplicates option or --automerge option):'),
                file=sys.stderr,
            )
            for title, formats in dir_dups:
                prints(' ', title, file=sys.stderr)
                for path in formats:
                    prints('   ', path)
            if file_duplicates:
                for title, path in file_duplicates:
                    prints(' ', title, file=sys.stderr)
                    prints('   ', path)

        if added_ids:
            prints(_('Added book ids: %s') % (', '.join(map(str, added_ids))))
        if merged_ids:
            prints(_('Merged book ids: %s') % (', '.join(map(str, merged_ids))))


def option_parser(get_parser: Callable[[str], OptionParser], args: Sequence[str]) -> OptionParser:
    parser = get_parser(
        _(
            '''\
%prog add [options] file1 file2 file3 ...

Add the specified files as books to the database. You can also specify folders, see
the folder related options below. Note that the options to set metadata, such as
--title, --authors, --tags, --languages, etc. are ignored for books added from folders.
To set metadata, specify the individual files instead.
'''
        )
    )
    parser.add_option(
        '-d',
        '--duplicates',
        action='store_true',
        default=False,
        help=_(
            'Add books to database even if they already exist. Comparison is done based on book titles and authors. Note that the {} option takes precedence.'
        ).format('--automerge'),
    )
    parser.add_option(
        '-m',
        '--automerge',
        type='choice',
        choices=('disabled', 'ignore', 'overwrite', 'new_record'),
        default='disabled',
        help=_(
            'If books with similar titles and authors are found, merge the incoming formats (files) automatically into'
            ' existing book records. A value of "ignore" means duplicate formats are discarded. A value of'
            ' "overwrite" means duplicate formats in the library are overwritten with the newly added files.'
            ' A value of "new_record" means that if any of the incoming formats already exist in the matching book record,'
            ' a new book record is created containing all the incoming formats. Incoming formats that are not already'
            ' present are also added to the existing book record.'
        ),
    )
    parser.add_option(
        '-e',
        '--empty',
        action='store_true',
        default=False,
        help=_(
            'Add an empty book (a book with no formats). This always creates a new book record, even if a book'
            ' with the same title and authors already exists. The {0} and {1} options have no effect with {2}.'
        ).format('--duplicates', '--automerge', '--empty'),
    )
    parser.add_option('-t', '--title', default=None, help=_('Set the title of the added book(s)'))
    parser.add_option('-a', '--authors', default=None, help=_('Set the authors of the added book(s)'))
    parser.add_option('-i', '--isbn', default=None, help=_('Set the ISBN of the added book(s)'))
    parser.add_option(
        '-I',
        '--identifier',
        default=[],
        action='append',
        help=_('Set the identifiers for this book, e.g. -I asin:XXX -I isbn:YYY'),
    )
    parser.add_option('-T', '--tags', default=None, help=_('Set the tags of the added book(s)'))
    parser.add_option(
        '-s',
        '--series',
        default=None,
        help=_('Set the series of the added book(s). If you omit --series-index, the series number defaults to 1, replacing any series number in the file.'),
    )
    parser.add_option(
        '-S',
        '--series-index',
        default=1.0,
        type=float,
        help=_(
            'Set the series number of the added book(s). This option only takes effect when you also specify --series,'
            ' even if the file already contains a series name.'
        ),
    )
    parser.add_option('-c', '--cover', default=None, help=_('Path to the cover to use for the added book'))
    parser.add_option(
        '-l',
        '--languages',
        default=None,
        help=_('A comma separated list of languages (best to use ISO639 language codes, though some language names may also be recognized)'),
    )

    g = OptionGroup(
        parser,
        _('ADDING FROM FOLDERS'),
        _('Options to control the adding of books from folders. By default only files that have extensions of known e-book file types are added.'),
    )

    def filter_pat(option: Option, opt: str, value: str, parser: OptionParser, action: str) -> None:
        rule = {'match_type': 'glob', 'query': value, 'action': action}
        try:
            getattr(parser.values, option.dest).append(compile_rule(rule))  # ty: ignore[invalid-argument-type]
        except Exception:
            raise OptionValueError(f'{value!r} is not a valid filename pattern')

    g.add_option(
        '-1',
        '--one-book-per-directory',
        action='store_true',
        default=False,
        help=_('Assume that each folder has only a single logical book and that all files in it are different e-book formats of that book'),
    )
    g.add_option('-r', '--recurse', action='store_true', default=False, help=_('Process folders recursively'))

    def fadd(opt: str, action: str, help: str) -> None:
        g.add_option(
            opt,
            action='callback',
            type='string',
            nargs=1,
            default=[],
            callback=filter_pat,
            dest='filters',
            callback_args=(action,),
            metavar=_('GLOB PATTERN'),
            help=help,
        )

    fadd(
        '--ignore',
        'ignore',
        _(
            'A filename (glob) pattern, files matching this pattern will be ignored when scanning folders for files.'
            ' Can be specified multiple times for multiple patterns. For example: *.pdf will ignore all PDF files'
        ),
    )
    fadd(
        '--add',
        'add',
        _(
            'A filename (glob) pattern, files matching this pattern will be added when scanning folders for files,'
            ' even if they are not of a known e-book file type. Can be specified multiple times for multiple patterns.'
        ),
    )
    parser.add_option_group(g)

    return parser


def main(opts: Values, args: list[str], dbctx: DBContext) -> int:
    aut = string_to_authors(opts.authors) if opts.authors else []
    tags = [x.strip() for x in opts.tags.split(',')] if opts.tags else []
    lcodes = [canonicalize_lang(x) for x in (opts.languages or '').split(',')]
    lcodes = [x for x in lcodes if x]
    identifiers = (x.partition(':')[::2] for x in opts.identifier)
    identifiers = {k.strip(): v.strip() for k, v in identifiers if k.strip() and v.strip()}
    if opts.empty:
        do_add_empty(dbctx, opts.title, aut, opts.isbn, tags, opts.series, opts.series_index, opts.cover, identifiers, lcodes)
        return 0
    if len(args) < 1:
        raise SystemExit(_('You must specify at least one file to add'))
    do_add(
        dbctx,
        args,
        opts.one_book_per_directory,
        opts.recurse,
        opts.duplicates,
        opts.title,
        aut,
        opts.isbn,
        tags,
        opts.series,
        opts.series_index,
        opts.cover,
        identifiers,
        lcodes,
        opts.filters,
        opts.automerge,
    )
    return 0
