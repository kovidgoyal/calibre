#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

import os
from typing import TYPE_CHECKING, cast

from calibre import prints
from calibre.ebooks.metadata import title_sort
from calibre.ebooks.metadata.book import TOP_LEVEL_IDENTIFIERS
from calibre.ebooks.metadata.book.base import field_from_string
from calibre.ebooks.metadata.book.serialize import metadata_from_client, read_cover
from calibre.ebooks.metadata.meta import opf_cover_path
from calibre.ebooks.metadata.opf import get_metadata
from calibre.srv.changes import metadata
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from optparse import Values

    from calibre.db.cache import Cache
    from calibre.db.cli.main import DBContext
    from calibre.ebooks.metadata.book.base import FieldMetadataDict, Metadata
    from calibre.library.field_metadata import FieldMetadata
    from calibre.srv.changes import ChangeEvent
    from calibre.utils.config import OptionParser

readonly = False
version = 0  # change this if you change signature of implementation()


def implementation(db: Cache, notify_changes: Callable[[ChangeEvent], None] | None, action: str, *args: object) -> FieldMetadata | Metadata | None:
    is_remote = notify_changes is not None
    if action == 'field_metadata':
        return db.field_metadata
    if action == 'opf':
        book_id, mi = cast('tuple[int, Metadata]', args)
        with db.write_lock:
            if not db.has_id(book_id):
                return
            if is_remote:
                mi = metadata_from_client(mi, db.field_metadata)
            changed_ids = db.set_metadata(book_id, mi, force_changes=True, allow_case_change=False)
            if is_remote:
                notify_changes(metadata(changed_ids))
            return db.get_metadata(book_id)
    if action == 'fields':
        book_id, fvals = cast('tuple[int, Sequence[tuple[str, object]]]', args)
        with db.write_lock:
            if not db.has_id(book_id):
                return
            # mi.set() can set any attribute, including the internal ones, so
            # only allow actual fields. title_sort is the alias main() sends,
            # isbn and language are aliases other clients can use.
            allowed = {key for key, m in settable_fields(db.field_metadata)} | {'title_sort', 'language'} | TOP_LEVEL_IDENTIFIERS
            if not all(isinstance(field, str) and field in allowed for field, val in fvals):
                raise ValueError('Cannot set unknown fields')
            mi = db.get_metadata(book_id)
            old_title, old_authors = mi.title, list(mi.authors)
            for field, val in fvals:
                if field.endswith('_index'):
                    sname = mi.get(field[:-6])
                    if sname:
                        mi.set(field[:-6], sname, extra=val)
                        if field == 'series_index':
                            assert isinstance(val, (int, float))  # from field_from_string()
                            mi.series_index = val  # extra has no effect for the builtin series field
                elif field == 'cover':
                    if is_remote:
                        mi.cover_data = None, val[1]  # ty: ignore[not-subscriptable]
                    else:
                        assert isinstance(val, str)  # a path, see main()
                        mi.cover = val
                        read_cover(mi)
                else:
                    mi.set(field, val)
            # Do not keep the sort values of the previous title and authors
            names = {field for field, val in fvals}
            if mi.title and mi.title != old_title and 'title_sort' not in names:
                mi.title_sort = title_sort(mi.title, lang=mi.languages[0] if mi.languages else None)
            if list(mi.authors or ()) != old_authors and 'author_sort' not in names:
                mi.author_sort = None  # db.set_metadata() generates it from the authors
            changed_ids = db.set_metadata(book_id, mi, force_changes=True, allow_case_change=True)
            if is_remote:
                notify_changes(metadata(changed_ids))
            return db.get_metadata(book_id)


def option_parser(get_parser: Callable[[str], OptionParser], args: Sequence[str]) -> OptionParser:
    parser = get_parser(
        _(
            '''
%prog set_metadata [options] book_id [/path/to/metadata.opf]

Set the metadata stored in the calibre database for the book identified by
book_id from the OPF file metadata.opf. book_id is a book id number from the
search command. You can get a quick feel for the OPF format by using the
--as-opf switch to the show_metadata command. You can also set the metadata of
individual fields with the --field option. If you use the --field option, there
is no need to specify an OPF file. If you specify both, the metadata from the
OPF file is applied first and then the specified fields override it.
'''
        )
    )
    parser.add_option(
        '-f',
        '--field',
        action='append',
        default=[],
        help=_(
            'The field to set. Format is field_name:value, for example: '
            '{0} tags:tag1,tag2. Use {1} to get a list of all field names. You '
            'can specify this option multiple times to set multiple fields. '
            'Note: For languages you must use the ISO639 language codes (e.g. '
            'en or eng for English, fr or fra for French and so on). For identifiers, the '
            'syntax is {0} {2}. For boolean (yes/no) fields use true and false '
            'or yes and no. For rating fields use a number of stars from 0 to 5, '
            'note that this is different from the set_custom command.'
        ).format('--field', '--list-fields', 'identifiers:isbn:XXXX,doi:YYYYY'),
    )
    parser.add_option(
        '-l',
        '--list-fields',
        action='store_true',
        default=False,
        help=_('List the metadata field names that can be used with the --field option'),
    )
    return parser


def settable_fields(fm: FieldMetadata) -> Iterator[tuple[str, FieldMetadataDict]]:
    for key in sorted(fm.all_field_keys()):
        m = fm[key]
        if key not in {'formats', 'series_sort', 'ondevice', 'path', 'last_modified', 'id', 'size', 'pages', 'cover'} and m['is_editable'] and m['name']:
            yield key, m
            if m['datatype'] == 'series':
                si = m.copy()
                si['name'] = m['name'] + ' Index'
                si['datatype'] = 'float'
                yield key + '_index', si
    c = fm['cover'].copy()
    c['datatype'] = 'text'
    yield 'cover', c


def get_fields(dbctx: DBContext) -> Iterator[tuple[str, FieldMetadataDict]]:
    return settable_fields(cast('FieldMetadata', dbctx.run('set_metadata', 'field_metadata')))


def main(opts: Values, args: list[str], dbctx: DBContext) -> int:
    if opts.list_fields:
        ans = get_fields(dbctx)
        prints('{:<40}'.format(_('Title')), _('Field name'), '\n')
        for key, m in ans:
            prints('{:<40}'.format(m['name']), key)
        return 0

    def verify_int(x: str) -> bool | None:
        try:
            int(x)
            return True
        except Exception:
            return False

    if len(args) < 1 or not verify_int(args[0]):
        raise SystemExit(_('You must specify a record id as the first argument'))
    if len(args) < 2 and not opts.field:
        raise SystemExit(_('You must specify either a field or an OPF file'))
    book_id = int(args[0])
    fvals: list[tuple[str, object]] = []

    # Validate and parse all fields before changing anything, so that an
    # invalid field does not leave the book partially updated
    if opts.field:
        fields = dict(get_fields(dbctx))
        fields['title_sort'] = fields['sort']
        vals = {}
        for x in opts.field:
            field, val = x.partition(':')[::2]
            if field == 'sort':
                field = 'title_sort'
            if field not in fields:
                raise SystemExit(_('{} is not a known field').format(field))
            if field == 'cover':
                path = os.path.abspath(os.path.expanduser(val))
                if not os.path.isfile(path):
                    raise SystemExit(_('The cover file %s does not exist') % path)
                val = dbctx.path(path)
            else:
                try:
                    val = field_from_string(field, val, fields[field])
                except ValueError as err:
                    raise SystemExit(str(err))
            vals[field] = val
        for field, val in sorted(  # ensure series_index fields are set last
            vals.items(), key=lambda k: 1 if k[0].endswith('_index') else 0
        ):
            if field.endswith('_index'):
                try:
                    val = float(val)  # ty: ignore[invalid-argument-type]
                except Exception:
                    raise SystemExit(_('The value {!r} is not a valid series index').format(val))
            fvals.append((field, val))

    if len(args) > 1:
        opf = os.path.abspath(args[1])
        if not os.path.exists(opf):
            raise SystemExit(_('The OPF file %s does not exist') % opf)
        with open(opf, 'rb') as stream:
            mi = get_metadata(stream)[0]
        mi.cover = opf_cover_path(mi, opf)
        final_mi = cast('Metadata | None', dbctx.run('set_metadata', 'opf', book_id, read_cover(mi)))
        if not final_mi:
            raise SystemExit(_('No book with id: %s in the database') % book_id)

    if fvals:
        final_mi = cast('Metadata | None', dbctx.run('set_metadata', 'fields', book_id, fvals))
        if not final_mi:
            raise SystemExit(_('No book with id: %s in the database') % book_id)

    prints(str(final_mi))
    return 0
